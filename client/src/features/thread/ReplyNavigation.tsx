import { ArrowDown, RotateCw, X } from 'lucide-react-native'
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { Platform, Pressable, ScrollView, StyleSheet, View,
  type ScrollViewInstance, type ViewInstance } from 'react-native'
import type { Message } from '../../api/chat'
import { ApiError } from '../../api/transport'
import { AppText, IconButton, Spinner } from '../../ui/controls'
import { space, target } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { useOrigins } from '../forwarding/Origins'
import { useChats } from '../chatContext'
import type { Anchor } from './geometry'
import { strings } from './strings'

type Visit = {
  source: Anchor
  target: string
  revision: number
} & ({ mode: 'local' | 'loading' | 'error' } | { mode: 'missing'; reason: string } |
  { mode: 'context'; ids: string[] })

export function useReplyNavigation() {
  const { thread, reloadChats, session, chat } = useChats()
  const origins = useOrigins()
  const jump = origins.jump?.membership === chat?.membership_id ? origins.jump : undefined
  const handled = useRef<typeof jump>(undefined)
  const { contextRevision, onContext, getContextMessage, messages } = thread
  const [visit, setVisit] = useState<Visit>()
  const [destination, setDestination] = useState<Anchor & { focusId?: string }>()
  const [highlighted, highlight] = useState<string>()
  const request = useRef<AbortController | null>(null)

  // A context window belongs to one membership and one generation of its history.
  // Keep the request alive until we leave the window so edits can update its rows.
  useLayoutEffect(() => () => request.current?.abort(), [])
  useLayoutEffect(() => {
    if (visit && visit.revision !== contextRevision) {
      request.current?.abort()
      setVisit(undefined)
    }
  }, [visit, contextRevision])

  useEffect(() => {
    if (visit?.mode !== 'local') return
    highlight(visit.target)
    const timer = setTimeout(() => highlight(undefined), 1800)
    return () => { clearTimeout(timer); highlight(undefined) }
  }, [visit])

  function open(target: string, source: Anchor, forceContext = false) {
    request.current?.abort()
    // A quote within the separate window still returns to the continuous feed.
    const base = { source: visit?.mode === 'context' ? visit.source : source, target, revision: contextRevision }
    if (!forceContext && messages.some(row => row.message_id === target)) {
      setVisit({ ...base, mode: 'local' })
      setDestination({ id: target, offset: space.lg })
      return
    }
    const controller = new AbortController()
    request.current = controller
    setVisit({ ...base, mode: 'loading' })
    void onContext(target, controller.signal).then(result => {
      if (controller.signal.aborted) return
      if (forceContext && jump?.back && !result.items.some(row => row.message_id === target && !row.deleted_at)) {
        origins.back(true)
        return
      }
      // Store identifiers only. The sync layer owns all copies of the text.
      setVisit({ ...base, mode: 'context', ids: result.items.map(item => item.message_id) })
    }, error => {
      if (controller.signal.aborted) return
      controller.abort()
      if (forceContext && jump?.back) {
        origins.back(true)
        return
      }
      if (error instanceof ApiError && (error.status === 403 || error.status === 404 ||
        error.code === 'stale_membership' || error.code === 'reply_target_deleted')) {
        reloadChats()
        setVisit({ ...base, mode: 'missing',
          reason: error.code === 'reply_target_deleted' ? strings.deleted : strings.unavailable })
      } else setVisit({ ...base, mode: 'error' })
    })
  }

  useEffect(() => {
    if (!jump || handled.current === jump || thread.locked || thread.loading) return
    // Route selection in useChat runs in a parent effect. Wait until it has bound
    // the context request to this chat before opening the window.
    const frame = requestAnimationFrame(() => {
      handled.current = jump
      if (jump.restore && messages.some(row => row.message_id === jump.target)) {
        request.current?.abort()
        setVisit(undefined)
        setDestination({ ...jump.restore, focusId: 'forward-' + jump.target })
        origins.clear()
      } else {
        open(jump.target, jump.restore ?? { id: jump.target, offset: space.lg }, true)
        if (jump.restore) origins.clear()
      }
    })
    return () => cancelAnimationFrame(frame)
  }, [jump, thread.locked, thread.loading, messages])

  function dismiss() {
    if (jump) origins.clear()
    request.current?.abort()
    setVisit(undefined)
  }

  function close() {
    if (jump?.back) {
      request.current?.abort()
      setVisit(undefined)
      origins.back()
      return
    }
    if (visit?.mode === 'local' || visit?.mode === 'context') {
      // An optimistic reply may have been acknowledged during the visit.
      const { source } = visit
      const sent = messages.find(row => row.message_id === source.id) ?? messages.find(row =>
        row.sender_id === session.profile.account_id && row.client_message_id === source.id)
      const id = sent?.message_id ?? source.id
      setDestination({ id, offset: source.offset, focusId: 'reply-quote-' + id })
    }
    dismiss()
  }

  const context = visit?.mode === 'context' && visit.revision === contextRevision
    ? visit.ids.map(getContextMessage).filter((row): row is Message => !!row) : undefined
  return { visit, destination, highlighted, context, open, close, dismiss, openingOrigin: !!jump?.back }
}

export function ReplyNavigation({ visit, close, retry }: {
  visit: Visit; close: () => void; retry: () => void
}) {
  const { colors } = useTheme()
  const { chat } = useChats()
  const { jump } = useOrigins()
  const backLabel = jump?.back && jump.membership === chat?.membership_id ? 'Вернуться к пересылке' : strings.backToReply
  const back = useRef<ViewInstance>(null)
  const showing = visit.mode === 'local' || visit.mode === 'context'
  useLayoutEffect(() => {
    if (showing && Platform.OS === 'web') (back.current as unknown as HTMLElement)?.focus({ preventScroll: true })
  }, [showing, visit.target])

  return <View style={[styles.bar, { backgroundColor: colors.surface, borderColor: colors.divider },
    !showing && styles.banner]}>
    {showing ? <Pressable ref={back} onPress={close} accessibilityRole="button" accessibilityLabel={backLabel}
      style={({ pressed }) => [styles.back, pressed && { backgroundColor: colors.pressed }]}>
      <SymbolIcon icon={ArrowDown} symbol="arrow.down" size={18} color={colors.accent} />
      <AppText variant="callout" tone="accent" style={styles.label}>{backLabel}</AppText>
    </Pressable> : <>
      {visit.mode === 'loading' && <Spinner color={colors.accent} />}
      <AppText accessibilityLiveRegion="polite" variant="callout" style={styles.label}
        tone={visit.mode === 'error' ? 'danger' : 'secondary'}>
        {visit.mode === 'loading' ? strings.findingOriginal : visit.mode === 'missing' ? visit.reason : strings.contextFailed}
      </AppText>
      {visit.mode === 'error' && <IconButton icon={RotateCw} symbol="arrow.clockwise"
        label={strings.reload} onPress={retry} />}
      <IconButton icon={X} symbol="xmark" label={ru.close} onPress={close} />
    </>}
  </View>
}

// The day label can fill a short viewport. Anchor to the bubble itself, as
// in the live history, without registering snapshot cells for read receipts.
export function ReplyContext({ rows, targetId, renderRow }: {
  rows: Message[]
  targetId: string
  renderRow: (item: Message, index: number, attach: (id: string, node: ViewInstance | null) => void) => ReactNode
}) {
  const view = useRef<ScrollViewInstance>(null)
  const target = useRef<ViewInstance>(null)
  const attach = useCallback((id: string, node: ViewInstance | null) => {
    if (id === targetId) target.current = node
  }, [targetId])
  const placed = useRef(false)
  const { colors } = useTheme()
  return <ScrollView ref={view} testID="reply-context" keyboardShouldPersistTaps="handled"
    style={[StyleSheet.absoluteFill, { backgroundColor: colors.canvas }]} contentContainerStyle={styles.context}>
    {rows.map((row, index) => <View key={row.message_id} onLayout={row.message_id === targetId ? event => {
      if (placed.current) return
      placed.current = true
      const scroll = view.current?.getNativeScrollRef()
      const y = scroll && target.current
        ? scroll.scrollTop + target.current.getBoundingClientRect().top - scroll.getBoundingClientRect().top - space.sm
        : event.nativeEvent.layout.y - space.lg
      view.current?.scrollTo({ y: Math.max(0, y), animated: false })
    } : undefined}>
      {renderRow(row, index, attach)}
    </View>)}
  </ScrollView>
}

const styles = StyleSheet.create({
  bar: { flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: space.sm,
    minHeight: target, borderBottomWidth: StyleSheet.hairlineWidth, paddingHorizontal: space.sm },
  banner: { position: 'absolute', top: 0, left: 0, right: 0, zIndex: 1 },
  back: { flexDirection: 'row', gap: space.sm, alignItems: 'center', justifyContent: 'center', minHeight: target,
    paddingHorizontal: space.sm, borderRadius: space.sm, flexShrink: 1 },
  label: { fontWeight: '600', flexShrink: 1 },
  context: { padding: space.md },
})
