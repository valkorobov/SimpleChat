import { useRouter } from 'expo-router'
import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { AppState, Platform, Pressable, StyleSheet, View } from 'react-native'
import { forwardOrigins, type ForwardOrigin } from '../../api/chat'
import { AppText } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { useChats, useSelectChat } from '../chatContext'
import type { Anchor } from '../thread/geometry'

type Jump = { membership: string; target: string; back?: { membership: string; anchor: Anchor }; restore?: Anchor }
type Origins = {
  watch: (id: string) => () => void
  entries?: Map<string, ForwardOrigin>
  open: (origin: ForwardOrigin, anchor: Anchor) => void
  jump?: Jump
  clear: () => void
  back: (unavailable?: boolean) => void
  unavailable: boolean
}
const Context = createContext<Origins | null>(null)
export const useOrigins = () => useContext(Context)!

// Includes copies in a separate quote window. A copy can have two mounted cells.
export function ForwardProvider({ children }: { children: ReactNode }) {
  const { session, chat, chats, online, reconnecting, chatsError, thread, reloadChats, checkOrigin, leaveVoice } = useChats()
  const select = useSelectChat()
  const router = useRouter()
  const [jump, setJump] = useState<Jump>()
  const restoreFocus = useRef<string | undefined>(undefined)
  const reached = useRef<Jump | undefined>(undefined)
  const [unavailable, setUnavailable] = useState(false)
  const [active, setActive] = useState(AppState.currentState !== 'inactive' && AppState.currentState !== 'background')
  const [epoch, setEpoch] = useState(0)
  const [ids, setIds] = useState('')
  const counts = useRef(new Map<string, number>())
  const watch = useCallback((id: string) => {
    const cells = counts.current
    cells.set(id, (cells.get(id) ?? 0) + 1)
    if (cells.get(id) === 1) setIds([...cells.keys()].sort().join(','))
    return () => {
      const remaining = (cells.get(id) ?? 1) - 1
      if (remaining) cells.set(id, remaining)
      else {
        cells.delete(id)
        setIds([...cells.keys()].sort().join(','))
      }
    }
  }, [])

  useEffect(() => {
    const change = AppState.addEventListener('change', state => {
      setActive(state === 'active')
      setEpoch(value => value + 1)
    })
    return () => change.remove()
  }, [])
  useEffect(() => {
    if (!unavailable) return
    const timer = setTimeout(() => setUnavailable(false), 5000)
    return () => clearTimeout(timer)
  }, [unavailable])

  const [data, setData] = useState<{ scope: string; entries: Map<string, ForwardOrigin> }>()
  const memberships = chats.filter(row => row.kind === 'group').map(row => row.membership_id).sort().join(',')
  const scope = online && active && !reconnecting && !chatsError && !thread.locked && chat
    ? [session.session_id, chat.membership_id, epoch, memberships].join('/') : ''
  // Recheck deletion of an original when its group advances.
  const seen = useRef(new Map<string, string>())
  useEffect(() => {
    const next = new Map(chats.map(row => [row.membership_id, row.last_event_seq]))
    if (data?.scope === scope && Array.from(data.entries.values()).some(row =>
      seen.current.get(row.membership_id) !== next.get(row.membership_id))) setEpoch(value => value + 1)
    seen.current = next
  }, [chats, scope, data])
  useEffect(() => {
    if (!jump) { reached.current = undefined; return }
    if (chat?.membership_id === jump.membership) reached.current = jump
    else if (reached.current === jump) setJump(undefined)
  }, [chat, jump])
  useEffect(() => {
    if (Platform.OS !== 'web' || !restoreFocus.current || data?.scope !== scope) return
    const id = restoreFocus.current
    if (!data.entries.has(id)) return
    restoreFocus.current = undefined
    if (document.activeElement === document.body) document.getElementById('forward-' + id)?.focus({ preventScroll: true })
  }, [scope, data])
  const pending = useRef<AbortController | null>(null)
  useLayoutEffect(() => () => pending.current?.abort(), [scope])
  useEffect(() => {
    if (!scope || !ids || !chat) { setData(undefined); return }
    const destination = chat
    const controller = new AbortController()
    const { signal } = controller
    async function refresh() {
      const copies = ids.split(',')
      const entries = new Map<string, ForwardOrigin>()
      while (copies.length && !signal.aborted) {
        const batch = copies.splice(0, 100)
        const rows = await forwardOrigins(session.session_id, destination, batch, signal)
        for (const row of rows) {
          if (batch.includes(row.copy_id) && chats.some(group => group.kind === 'group' &&
            group.chat_id === row.chat_id && group.membership_id === row.membership_id)) entries.set(row.copy_id, row)
        }
      }
      if (!signal.aborted) setData({ scope, entries })
    }
    const run = () => void refresh().catch(() => {
      if (signal.aborted) return
      setData(undefined)
      timer = setTimeout(run, 15_000)
    })
    let timer = setTimeout(run, 60)
    return () => { clearTimeout(timer); controller.abort() }
  }, [scope, ids])

  async function open(origin: ForwardOrigin, anchor: Anchor) {
    const group = chats.find(row => row.membership_id === origin.membership_id && row.chat_id === origin.chat_id)
    if (!chat || !scope || !group || !origin.message_id || leaveVoice.current) return
    pending.current?.abort()
    const controller = new AbortController()
    pending.current = controller
    const target = origin.message_id
    const available = await checkOrigin(group, target, controller.signal).catch(() => false)
    if (controller.signal.aborted || leaveVoice.current) return
    if (!available) {
      setUnavailable(true)
      setEpoch(value => value + 1)
      reloadChats()
      return
    }
    setJump({ membership: group.membership_id, target, back: { membership: chat.membership_id, anchor } })
    select(group)
  }
  function back(missing = false) {
    if (missing) {
      setUnavailable(true)
      setEpoch(value => value + 1)
      reloadChats()
    }
    const previous = jump?.back
    const copy = chats.find(row => row.membership_id === previous?.membership)
    if (!copy || !previous) {
      setJump(undefined)
      router.replace('/chats')
      return
    }
    restoreFocus.current = previous.anchor.id
    setJump({ membership: copy.membership_id, target: previous.anchor.id, restore: previous.anchor })
    select(copy)
  }

  return <Context.Provider value={{ watch, entries: scope && scope === data?.scope ? data.entries : undefined,
    open, jump, clear: () => setJump(undefined), back, unavailable }}>{children}</Context.Provider>
}

export function HeaderLine({ author, title, onPress, id }: {
  author: string; title?: string; onPress?: () => void; id?: string
}) {
  const label = 'Открыть исходное сообщение в группе «' + title + '»'
  return <View style={styles.line}>
    <AppText numberOfLines={1} variant="caption" tone="secondary" style={styles.name}>Переслано · {author}</AppText>
    {!!title && <>
      <AppText variant="caption" tone="secondary"> · </AppText>
      {onPress && Platform.OS === 'web' ? <button type="button" role="link" id={'forward-' + id}
        aria-label={label} onClick={onPress} style={{ cursor: 'pointer', padding: 0, border: 0,
          background: 'transparent', minWidth: 0, flexShrink: 1 }}>
        <AppText numberOfLines={1} variant="caption" tone="accent" style={styles.link}>{title}</AppText>
      </button> : onPress ? <Pressable nativeID={'forward-' + id} accessibilityRole="link" accessibilityLabel={label}
        onPress={onPress} style={styles.name} hitSlop={4}>
        <AppText numberOfLines={1} variant="caption" tone="accent" style={styles.link}>{title}</AppText>
      </Pressable> : <AppText numberOfLines={1} variant="caption" tone="secondary" style={styles.name}>{title}</AppText>}
    </>}
  </View>
}

export function ForwardHeader({ id, author, capture }: { id: string; author: string; capture: (id: string) => Anchor }) {
  const { watch, entries, open } = useOrigins()
  useEffect(() => watch(id), [watch, id])
  const origin = entries?.get(id)
  return <HeaderLine id={id} author={author} title={origin?.group_title}
    onPress={origin?.message_id ? () => open(origin, capture(id)) : undefined} />
}

const styles = StyleSheet.create({
  line: { flexDirection: 'row', alignItems: 'center', marginBottom: space.xs, maxWidth: '100%' },
  name: { flexShrink: 1, minWidth: 0 },
  link: { fontWeight: '600' },
})
