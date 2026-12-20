import { useHeaderHeight } from 'expo-router/react-navigation'
import { ArrowDown, ArrowLeft, Ellipsis, MessagesSquare } from 'lucide-react-native'
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import {
  ActivityIndicator, FlatList, Keyboard, KeyboardAvoidingView, Platform, Pressable,
  StyleSheet, Text, View, type NativeScrollEvent, type NativeSyntheticEvent,
} from 'react-native'
import type { Chat, Message } from '../../api/chat'
import type { Pending } from '../../sync/outbox'
import { isIPhone } from '../../platform/iphone'
import { PhoneToolbar } from './PhoneHeader'
import { Avatar } from '../../ui/Avatar'
import { IconButton } from '../../ui/controls'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { groups } from '../groups/strings'
import { Bubble, type Actions, type Row } from './Bubble'
import { Composer, type ComposerProps } from './Composer'
import { strings } from './strings'
import { useReadPosition } from './useReadPosition'

type ThreadProps = ComposerProps & Actions & {
  chat: Chat
  accountId: string
  messages: Message[]
  snapshotSeq: string
  pending: Pending[]
  loading: boolean
  error?: string
  hasMore: boolean
  fetchingMore: boolean
  onLoadMore: () => void
  onReload: () => void
  active: boolean
  onRead: (seq: string) => void
  onBack?: () => void
  positions?: Map<string, number>
}

export function Thread(props: ThreadProps) {
  const { colors } = useTheme()
  const { show } = useChats()
  const { chat, onBack, error, onReload } = props
  const headerHeight = useHeaderHeight()
  return (
    <KeyboardAvoidingView
      style={[styles.root, { backgroundColor: colors.canvas, paddingTop: isIPhone ? headerHeight : 0 }]}
      behavior={Platform.OS === 'ios' ? 'padding' : undefined}
    >
      {isIPhone && onBack ? <PhoneToolbar back={onBack} /> : <View style={[styles.header, { backgroundColor: colors.surface, borderColor: colors.divider }]}>
        {onBack && (
          <Pressable
            onPress={onBack}
            accessibilityRole="button"
            accessibilityLabel={strings.back}
            style={styles.back}
          >
            <ArrowLeft size={24} color={colors.accent} />
          </Pressable>
        )}
        <Avatar name={chat.title} size={44} chat={chat} />
        <Pressable style={styles.peer} accessibilityRole="button"
          accessibilityLabel={chat.title} onPress={() => show('chatInfo')}>
          <Text accessibilityRole="header" numberOfLines={1} style={[styles.title, { color: colors.text }]}>
            {chat.title}
          </Text>
          <Text numberOfLines={1} style={[styles.username, { color: colors.secondary }]}>
            {chat.kind === 'group' ? groups.people(chat.members_count) : '@' + chat.peer?.username.replace(/^@/, '')}
          </Text>
        </Pressable>
        <IconButton label={groups.chatInfo} icon={Ellipsis} onPress={() => show('chatInfo')} />
      </View>}
      {error && (
        <View style={[styles.error, { backgroundColor: colors.surface }]}>
          <Text accessibilityRole="alert" style={[styles.text, { color: colors.danger }]}>{error}</Text>
          <Pressable style={styles.action} accessibilityRole="button" onPress={onReload}>
            <Text style={[styles.link, { color: colors.accent }]}>{strings.reload}</Text>
          </Pressable>
        </View>
      )}
      <History key={chat.membership_id} {...props} />
      {chat.blocked ? <Text style={{ color: colors.secondary, backgroundColor: colors.surface,
        padding: 16, fontSize: 16, textAlign: 'center' }}>{groups.noSending}</Text> :
        <Composer key={'composer:' + chat.membership_id} getDraft={props.getDraft} subscribeDraft={props.subscribeDraft}
          onDraft={props.onDraft} onSend={props.onSend} />}
    </KeyboardAvoidingView>
  )
}

function History({
  messages, pending, chat, accountId, loading, error, hasMore, fetchingMore, snapshotSeq,
  onLoadMore, onRetry, onDiscard, positions, active, onRead,
}: ThreadProps) {
  const { show, thread: { onChangeMessage }, session } = useChats()
  const handlers = useRef({ onRetry, onDiscard, onChangeMessage })
  useLayoutEffect(() => { handlers.current = { onRetry, onDiscard, onChangeMessage } })
  const actions = useMemo(() => ({
    onMenu: (messageId: string) => show({ messageId }),
    onView: (attachmentId: string) => show({ attachmentId }),
    onRetry: (id: string) => handlers.current.onRetry(id),
    onDiscard: (id: string) => handlers.current.onDiscard(id),
    onReaction: (id: string, emoji: string, add: boolean) =>
      handlers.current.onChangeMessage(id, { kind: 'reaction', emoji, add }),
  }), [show])
  const { colors } = useTheme()
  const rows = useMemo<Row[]>(() => {
    if (!pending.length) return messages
    // A snapshot can arrive before the send promise settles or the outbox is reconciled.
    const waiting = new Map(pending.map(item => [item.id, item]))
    for (const message of messages) {
      if (message.sender_id === accountId && message.client_message_id) waiting.delete(message.client_message_id)
    }
    return [...messages, ...waiting.values()]
  }, [messages, pending, accountId])
  const [boundary] = useState(() => ({
    count: chat.unread_count, last: chat.last_event_seq, read: chat.last_read_seq,
  }))
  const loadedBoundary = BigInt(snapshotSeq) >= BigInt(boundary.last)
  const unreadIndex = useMemo(() => {
    let remaining = boundary.count
    if (!remaining || !loadedBoundary) return -1
    // Count backwards from the opening snapshot. Its first unread may be on an older page.
    for (let i = messages.length - 1; i >= 0; i--) {
      const message = messages[i]
      if (BigInt(message.created_seq) <= BigInt(boundary.read)) break
      if (message.sender_id !== accountId && BigInt(message.created_seq) <= BigInt(boundary.last)) {
        if (message.deleted_at && BigInt(message.updated_seq) <= BigInt(boundary.last)) continue
        if (--remaining === 0) {
          // A deletion after opening removes the count, not the next unread row.
          for (let j = i; j < messages.length; j++) {
            if (BigInt(messages[j].created_seq) > BigInt(boundary.last)) break
            if (!messages[j].deleted_at && messages[j].sender_id !== accountId) return j
          }
          return -1
        }
      }
    }
    return -1
  }, [boundary, loadedBoundary, messages, accountId])
  const [seeking, setSeeking] = useState(false)
  const caughtUp = BigInt(messages.at(-1)?.created_seq ?? '0') <= BigInt(snapshotSeq)
  const read = useReadPosition(active && caughtUp && !seeking && !loading, onRead)
  const list = useRef<FlatList<Row>>(null)
  const restore = useRef(positions?.get(chat.membership_id))
  const pinned = useRef(restore.current === undefined)
  const scroll = useRef({ y: 0, height: 0, firstId: messages[0]?.message_id })
  const [showJump, setShowJump] = useState(false)
  const [unseenSince, setUnseenSince] = useState<string>()
  const arrivals = useMemo(() => {
    if (!unseenSince) return 0
    let count = 0
    for (let i = messages.length - 1; i >= 0 && BigInt(messages[i].created_seq) > BigInt(unseenSince); i--) {
      if (!messages[i].deleted_at && messages[i].sender_id !== accountId) count++
    }
    return count
  }, [messages, unseenSince, accountId])
  const last = useRef(messages.at(-1)?.created_seq)

  useEffect(() => {
    if (!seeking || fetchingMore) return
    if (error || (unreadIndex < 0 && !hasMore)) {
      setSeeking(false)
    } else if (unreadIndex < 0) {
      onLoadMore()
    } else {
      const frame = requestAnimationFrame(() => {
        pinned.current = false
        list.current?.scrollToIndex({ index: unreadIndex, animated: false })
        setSeeking(false)
      })
      return () => cancelAnimationFrame(frame)
    }
  }, [seeking, fetchingMore, error, unreadIndex, hasMore, onLoadMore])

  useLayoutEffect(() => {
    const before = last.current
    last.current = messages.at(-1)?.created_seq
    if (!before || before === last.current || pinned.current) return
    setUnseenSince(value => value ?? before)
  }, [messages])

  // UIKit animates the viewport after FlatList's first layout notification.
  // Remember whether we were following the end before the keyboard moved.
  const followKeyboard = useRef(false)
  useEffect(() => {
    if (!isIPhone) return
    const willShow = Keyboard.addListener('keyboardWillShow', () => {
      followKeyboard.current = pinned.current
    })
    const didShow = Keyboard.addListener('keyboardDidShow', () => {
      if (followKeyboard.current) scrollToLatest()
      followKeyboard.current = false
    })
    const hide = Keyboard.addListener('keyboardWillHide', () => { followKeyboard.current = false })
    return () => { willShow.remove(); didShow.remove(); hide.remove() }
  }, [])

  function scrollToLatest() {
    pinned.current = true
    list.current?.scrollToOffset({ offset: scroll.current.height, animated: false })
  }

  function onScroll({ nativeEvent }: NativeSyntheticEvent<NativeScrollEvent>) {
    read.schedule()
    const { contentOffset, contentSize, layoutMeasurement } = nativeEvent
    const y = Math.max(0, contentOffset.y)
    const previous = scroll.current.y
    scroll.current.y = y
    const nearEnd = contentSize.height - y - layoutMeasurement.height < 48
    if (!nearEnd && followKeyboard.current) return
    pinned.current = nearEnd
    setShowJump(!nearEnd)
    if (nearEnd) {
      positions?.delete(chat.membership_id)
      setUnseenSince(undefined)
    } else {
      positions?.set(chat.membership_id, y)
      if (y < previous && y < 96 && hasMore && !fetchingMore && !error) onLoadMore()
    }
  }

  function contentResized(_: number, height: number) {
    const state = scroll.current
    const firstId = messages[0]?.message_id
    if (restore.current !== undefined && firstId) {
      list.current?.scrollToOffset({ offset: restore.current, animated: false })
      restore.current = undefined
    } else if (pinned.current) {
      list.current?.scrollToOffset({ offset: height, animated: false })
    } else if (Platform.OS === 'web' && state.firstId && firstId !== state.firstId) {
      // RN Web has no maintainVisibleContentPosition. Compensate for prepended rows.
      list.current?.scrollToOffset({ offset: state.y + height - state.height, animated: false })
    }
    state.firstId = firstId
    state.height = height
    read.ready()
  }

  if (!rows.length) {
    return (
      <View style={styles.empty}>
        {loading ? <ActivityIndicator accessibilityLabel={strings.loading} color={colors.accent} /> :
          !error && <>
            <View style={[styles.badge, { backgroundColor: colors.sent }]}>
              <MessagesSquare size={28} color={colors.accent} />
            </View>
            <Text style={[styles.text, { color: colors.secondary }]}>{strings.firstMessage}</Text>
          </>}
      </View>
    )
  }

  return (
    <View style={styles.root}>
      {loadedBoundary && boundary.count > 0 && unreadIndex < 0 && hasMore && !error && (
        <Pressable
          accessibilityRole="button"
          accessibilityLabel={strings.firstUnread}
          style={styles.action}
          onPress={() => setSeeking(true)}
          disabled={seeking}
        >
          {seeking ? <ActivityIndicator color={colors.accent} /> :
            <Text style={[styles.link, { color: colors.accent }]}>{strings.firstUnread}</Text>}
        </Pressable>
      )}
      <View style={styles.root} ref={read.viewport} collapsable={false} testID="message-history">
        <FlatList
          ref={list}
          data={rows}
          keyExtractor={row => 'message_id' in row ? row.message_id : row.id}
          initialNumToRender={52}
          maxToRenderPerBatch={50}
          keyboardShouldPersistTaps="handled"
          keyboardDismissMode="interactive"
          contentContainerStyle={styles.feed}
          scrollEventThrottle={16}
          onScrollBeginDrag={() => { followKeyboard.current = false }}
          onScroll={onScroll}
          onScrollToIndexFailed={({ index, averageItemLength }) =>
            list.current?.scrollToOffset({ offset: index * averageItemLength, animated: false })}
          onLayout={() => {
            if (pinned.current) scrollToLatest()
            read.schedule()
          }}
          onContentSizeChange={contentResized}
          maintainVisibleContentPosition={Platform.OS === 'web' ? undefined : { minIndexForVisible: 1 }}
          ListHeaderComponent={hasMore ? (
            <Pressable
              onPress={onLoadMore}
              disabled={fetchingMore}
              accessibilityRole="button"
              accessibilityLabel={strings.earlier}
              style={styles.action}
            >
              {fetchingMore ? <ActivityIndicator color={colors.accent} /> :
                <Text style={[styles.link, { color: colors.accent }]}>{strings.earlier}</Text>}
            </Pressable>
          ) : undefined}
          renderItem={({ item, index }) => {
            const mine = !('sender_id' in item) || item.sender_id === accountId
            return (
              <Bubble
                row={item}
                sessionId={session.session_id}
                previous={rows[index - 1]}
                mine={mine}
                blocked={chat.blocked}
                author={mine ? strings.me : ('author' in item && item.author?.display_name) || chat.peer?.display_name || groups.member}
                showAuthor={chat.kind === 'group' && !mine}
                firstUnread={index === unreadIndex}
                track={read.track}
                {...actions}
              />
            )
          }}
        />
      </View>
      {showJump && (
        <Pressable
          onPress={scrollToLatest}
          accessibilityRole="button"
          accessibilityLabel={arrivals ? `${strings.jump}, ${arrivals}` : strings.bottom}
          style={[styles.jump, { backgroundColor: colors.accent }]}
        >
          <ArrowDown color={colors.onAccent} size={20} />
          {arrivals > 0 && <Text style={[styles.count, { color: colors.onAccent }]}>{arrivals}</Text>}
        </Pressable>
      )}
    </View>
  )
}

const styles = StyleSheet.create({
  root: { flex: 1, minHeight: 0, minWidth: 0 },
  header: {
    flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 16,
    paddingVertical: 12, borderBottomWidth: StyleSheet.hairlineWidth,
  },
  back: { width: 44, height: 44, alignItems: 'center', justifyContent: 'center', marginLeft: -12, marginRight: -8 },
  peer: { flex: 1, minWidth: 0 },
  title: { fontSize: 20, lineHeight: 26, fontWeight: '600' },
  username: { fontSize: 13, lineHeight: 18 },
  feed: { paddingVertical: 12, paddingHorizontal: 16 },
  empty: { flex: 1, justifyContent: 'center', alignItems: 'center', paddingHorizontal: 24, gap: 16 },
  badge: { width: 64, height: 64, borderRadius: 32, alignItems: 'center', justifyContent: 'center' },
  text: { fontSize: 16, lineHeight: 22, textAlign: 'center' },
  error: { paddingHorizontal: 16, paddingTop: 8, alignItems: 'center' },
  action: { minHeight: 44, justifyContent: 'center', alignSelf: 'center', alignItems: 'center' },
  link: { fontSize: 16, lineHeight: 22, textAlign: 'center', textDecorationLine: 'underline' },
  jump: {
    position: 'absolute', right: 16, bottom: 12, flexDirection: 'row', alignItems: 'center',
    justifyContent: 'center', gap: 4, paddingHorizontal: 12, minHeight: 44, borderRadius: 22,
  },
  count: { fontSize: 13, lineHeight: 18, fontWeight: '600' },
})
