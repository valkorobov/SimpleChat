import { useHeaderHeight } from 'expo-router/react-navigation'
import { ArrowDown, ChevronLeft, Info, MessagesSquare } from 'lucide-react-native'
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type RefObject } from 'react'
import {
  FlatList, KeyboardAvoidingView, Platform, Pressable, StyleSheet, View, type ViewInstance,
} from 'react-native'
import type { Chat, Message } from '../../api/chat'
import type { Pending } from '../../sync/outbox'
import { outgoingStatus } from '../../sync/read'
import { isIOS } from '../../platform/apple'
import { useKeyboardInset } from '../../ui/tablet'
import { PhoneToolbar } from './PhoneHeader'
import { Avatar } from '../../ui/Avatar'
import { AppText, IconButton, Loading, Spinner } from '../../ui/controls'
import { nativeActions } from '../../ui/interactions'
import { layout, space, target } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import type { MenuAnchor } from '../../ui/platformTypes'
import { useTheme } from '../../ui/theme'
import { useChats, type MessageMode } from '../chatContext'
import { SkipToComposer } from '../conversations/ChatNavigation'
import { canModerate } from '../groups/permissions'
import { useMembers } from '../groups/useMembers'
import { groups } from '../groups/strings'
import { WebSubtitle } from '../presence'
import { Bubble, type Actions } from './Bubble'
import { replyAuthor } from './Quote'
import { ReplyContext, ReplyNavigation, useReplyNavigation } from './ReplyNavigation'
import type { Anchor } from './geometry'
import { firstUnread, joins, newDay, rowKey, timeline, type Row } from './timeline'
import { useFeedPosition } from './useFeedPosition'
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
  positions: Map<string, Anchor>
}

export function Thread(props: ThreadProps) {
  const { colors } = useTheme()
  const { show, detailWidth } = useChats()
  const keyboardInset = useKeyboardInset()
  const { chat, onBack, error, onReload } = props
  const compactTitle = detailWidth < 358 && chat.kind === 'direct'
  const headerHeight = useHeaderHeight()
  const footer = useRef<ViewInstance>(null)
  const [available, setAvailable] = useState(0)
  const [choosing, setChoosing] = useState(false)
  const navigation = useReplyNavigation()
  const { visit, close, open } = navigation
  const send: ComposerProps['onSend'] = media => {
    const sent = props.onSend(media)
    function finish(ok: boolean) {
      // Return to the live feed so the outgoing message and any retry are visible.
      if (ok && visit && visit.mode !== 'local') navigation.dismiss()
      return ok
    }
    return typeof sent === 'boolean' ? finish(sent) : sent.then(finish)
  }
  return (
    <KeyboardAvoidingView
      style={[styles.root, { backgroundColor: colors.canvas, paddingTop: isIOS ? headerHeight : 0,
        paddingBottom: keyboardInset }]}
      enabled={keyboardInset === undefined}
      behavior={isIOS && keyboardInset === undefined ? 'padding' : undefined}
    >
      {isIOS ? <PhoneToolbar back={onBack} /> : <View style={[styles.header, { borderColor: colors.divider,
        backgroundColor: colors.canvas }]}>
        {onBack ? <IconButton icon={ChevronLeft} label={strings.back} onPress={onBack} /> : <View style={layout.icon} />}
        <View accessibilityRole="header" accessibilityLabel={chat.title} style={{ minWidth: 0, flexShrink: 1 }}>
          <Pressable nativeID="thread-title" style={[styles.peer, compactTitle && styles.compactPeer]} accessibilityRole="button"
            accessibilityLabel={chat.title} aria-describedby="thread-subtitle" onPress={() => show('chatInfo')}>
            <Avatar name={chat.title} size={38} chat={chat} />
            <View style={{ minWidth: 0, flexShrink: 1 }}>
              <AppText variant="headline" numberOfLines={1}>{chat.title}</AppText>
              <WebSubtitle chat={chat} compact={compactTitle} />
            </View>
          </Pressable>
        </View>
        <IconButton label={groups.chatInfo} icon={Info} onPress={() => show('chatInfo')} />
      </View>}
      {error && (
        <View style={[styles.error, { backgroundColor: colors.surface }]}>
          <AppText accessibilityRole="alert" tone="danger" style={styles.text}>{error}</AppText>
          <Pressable style={styles.action} accessibilityRole="button" onPress={onReload}>
            <AppText variant="callout" tone="accent" style={styles.link}>{strings.reload}</AppText>
          </Pressable>
        </View>
      )}
      {Platform.OS === 'web' && !chat.blocked && <SkipToComposer />}
      <View style={styles.root}>
        {visit && <ReplyNavigation visit={visit} close={close} retry={() => open(visit.target, visit.source)} />}
        {/* Reserve reading space below the return bar, including when its label wraps. */}
        <View style={styles.root} onLayout={event => setAvailable(event.nativeEvent.layout.height)}>
          <History {...props} navigation={navigation} footer={footer} active={props.active && (!choosing || chat.blocked)} />
          <View ref={footer} collapsable={false} testID="thread-footer">
            {chat.blocked ? <AppText tone="secondary" style={[styles.text, { backgroundColor: colors.surface,
              padding: space.lg }]}>{groups.noSending}</AppText> :
              <Composer active={props.active} available={available} onChoosing={setChoosing} getDraft={props.getDraft}
                subscribeDraft={props.subscribeDraft} onDraft={props.onDraft} onSend={send} />}
          </View>
        </View>
      </View>
    </KeyboardAvoidingView>
  )
}

const ignore = () => {}

function History({
  messages, pending, chat, accountId, loading, error, hasMore, fetchingMore, snapshotSeq,
  onLoadMore, onRetry, onDiscard, positions, active, onRead, footer, navigation,
}: ThreadProps & { footer: RefObject<ViewInstance | null>; navigation: ReturnType<typeof useReplyNavigation> }) {
  const { show, thread, session, onMenuVisible } = useChats()
  const { onChangeMessage, onReply, onSendWithoutReply, canReply, getReply } = thread
  const { visit, destination, highlighted, context, open } = navigation
  const roster = useMembers(chat, nativeActions && chat.role === 'admin')
  const { colors } = useTheme()
  const rows = useMemo(() => timeline(messages, pending, accountId), [messages, pending, accountId])
  const [boundary] = useState(() => ({
    count: chat.unread_count, last: chat.last_event_seq, read: chat.last_read_seq,
  }))
  const loadedBoundary = BigInt(snapshotSeq) >= BigInt(boundary.last)
  const unreadIndex = useMemo(() => loadedBoundary ? firstUnread(messages, boundary, accountId) : -1,
    [boundary, loadedBoundary, messages, accountId])
  const [seeking, setSeeking] = useState(false)
  const caughtUp = BigInt(messages.at(-1)?.created_seq ?? '0') <= BigInt(snapshotSeq)
  const read = useReadPosition(thread.trackRead && active && caughtUp && !seeking && !loading && (!visit || visit.mode === 'local'),
    onRead, footer)
  const { list, divider, pinned, away, attach, capture, align, latest, beginDrag, seek, onScroll } = useFeedPosition({
    membershipId: chat.membership_id, positions, rows, read, destination,
    loadEarlier: !visit && hasMore && !fetchingMore && !error ? onLoadMore : undefined,
  })
  const handlers = useRef({ onRetry, onDiscard, onChangeMessage, onReply, onSendWithoutReply, open })
  useLayoutEffect(() => {
    handlers.current = { onRetry, onDiscard, onChangeMessage, onReply, onSendWithoutReply, open }
  })
  const actions = useMemo(() => ({
    onMenu: (messageId: string, mode?: MessageMode, anchor?: MenuAnchor) => show({ messageId, mode, anchor }),
    onView: (attachmentId: string) => show({ attachmentId }),
    onRetry: (id: string) => handlers.current.onRetry(id),
    onDiscard: (id: string) => handlers.current.onDiscard(id),
    onReply: (id: string) => handlers.current.onReply(id),
    onSendWithoutReply: (id: string) => handlers.current.onSendWithoutReply(id),
    onJump: (target: string, source: string) => handlers.current.open(target, capture(source)),
    onReaction: (id: string, emoji: string, add: boolean) =>
      handlers.current.onChangeMessage(id, { kind: 'reaction', emoji, add }),
  }), [show, capture])
  const continuous = useRef<ViewInstance>(null)
  useLayoutEffect(() => {
    if (Platform.OS === 'web' && continuous.current) {
      const element = continuous.current as unknown as HTMLElement
      element.inert = !!context
    }
  }, [!!context, !!rows.length])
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
        seek(unreadIndex)
        setSeeking(false)
      })
      return () => cancelAnimationFrame(frame)
    }
  }, [seeking, fetchingMore, error, unreadIndex, hasMore, onLoadMore, seek])

  useLayoutEffect(() => {
    const before = last.current
    last.current = messages.at(-1)?.created_seq
    if (!away || pinned.current) return setUnseenSince(undefined)
    if (!before || before === last.current) return
    setUnseenSince(value => value ?? before)
  }, [messages, away, pinned])

  function bubble(item: Row, index: number, contextRows?: Message[], attachCell = attach) {
    const sequence = contextRows ?? rows
    const mine = !('sender_id' in item) || item.sender_id === accountId
    const original = 'message_id' in item ? item.reply_to?.message_id : item.replyToId
    const quote = original ? getReply(original) : undefined
    const unread = contextRows ? -1 : unreadIndex
    return <Bubble
      row={item}
      sessionId={session.session_id}
      day={newDay(item, sequence[index - 1])}
      joinedAbove={joins(sequence[index - 1], item, accountId, index === unread)}
      joinedBelow={joins(item, sequence[index + 1], accountId, index + 1 === unread)}
      attach={attachCell}
      mine={mine}
      highlighted={rowKey(item) === (contextRows ? visit?.target : highlighted)}
      canReply={canReply}
      quote={quote}
      quoteAuthor={replyAuthor(quote, accountId, chat)}
      receipt={'message_id' in item ? outgoingStatus(chat, item, accountId) : undefined}
      moderate={!mine && nativeActions && 'sender_id' in item && canModerate(chat, item.sender_id,
        roster.role === 'admin' ? roster.data?.items : undefined)}
      onMenuVisible={onMenuVisible}
      blocked={chat.blocked}
      author={mine ? strings.me : ('author' in item && item.author?.display_name) || chat.peer?.display_name || groups.member}
      showAuthor={chat.kind === 'group' && !mine}
      divider={index === unread ? divider : undefined}
      track={contextRows ? ignore : read.track}
      {...actions}
    />
  }

  if (rows.length) {
    return (
      <View style={styles.root}>
        <View ref={continuous} style={[styles.root, context && { opacity: 0 }]} aria-hidden={!!context}
          pointerEvents={context ? 'none' : 'auto'}>
          {loadedBoundary && boundary.count > 0 && unreadIndex < 0 && hasMore && !error && (
            <Pressable
              accessibilityRole="button"
              accessibilityLabel={strings.firstUnread}
              style={styles.action}
              onPress={() => setSeeking(true)}
              disabled={seeking} aria-busy={seeking}
            >
              {seeking ? <Spinner color={colors.accent} /> :
                <AppText variant="callout" tone="accent" style={styles.link}>{strings.firstUnread}</AppText>}
            </Pressable>
          )}
          <View style={styles.root} ref={read.viewport} collapsable={false} testID="message-history">
            <FlatList
              ref={list}
              data={rows}
              keyExtractor={rowKey}
              initialNumToRender={52}
              maxToRenderPerBatch={50}
              keyboardShouldPersistTaps="handled"
              keyboardDismissMode="interactive"
              contentContainerStyle={styles.feed}
              scrollEventThrottle={16}
              onScrollBeginDrag={() => { beginDrag() }}
              onScroll={onScroll}
              onScrollToIndexFailed={({ index, averageItemLength }) =>
                list.current?.scrollToOffset({ offset: index * averageItemLength, animated: false })}
              onLayout={align}
              onContentSizeChange={align}
              maintainVisibleContentPosition={Platform.OS === 'web' ? undefined : { minIndexForVisible: 1 }}
              ListHeaderComponent={hasMore ? (
                <Pressable
                  onPress={onLoadMore}
                  disabled={fetchingMore} aria-busy={fetchingMore}
                  accessibilityRole="button"
                  accessibilityLabel={strings.earlier}
                  style={styles.action}
                >
                  {fetchingMore ? <Spinner color={colors.accent} /> :
                    <AppText variant="callout" tone="accent" style={styles.link}>{strings.earlier}</AppText>}
                </Pressable>
              ) : undefined}
              renderItem={({ item, index }) => bubble(item, index)}
            />
          </View>
          {away && (
            <Pressable
              ref={read.jump}
              onPress={latest}
              accessibilityRole="button"
              accessibilityLabel={arrivals ? `${strings.jump}, ${arrivals}` : strings.bottom}
              style={({ pressed }) => [styles.jump, { backgroundColor: pressed ? colors.pressed : colors.surface,
                borderColor: colors.outline }]}
            >
              <SymbolIcon icon={ArrowDown} symbol="arrow.down" bold color={colors.accent} size={20} />
              {arrivals > 0 && <AppText variant="caption" tone="accent" style={styles.count}>{arrivals}</AppText>}
            </Pressable>
          )}
        </View>
        {context && visit && <ReplyContext key={visit.target} rows={context} targetId={visit.target}
          renderRow={(item, index, attachCell) => bubble(item, index, context, attachCell)} />}
      </View>
    )
  }

  return (
    <View style={styles.empty}>
      {loading ? <Loading text={strings.loading} /> :
        !error && <>
          <View style={[styles.badge, { backgroundColor: colors.sent }]}>
            <SymbolIcon icon={MessagesSquare} symbol="bubble.left.and.bubble.right" size={28} color={colors.text} />
          </View>
          <AppText tone="secondary" style={styles.text}>{strings.firstMessage}</AppText>
        </>}
    </View>
  )
}

const styles = StyleSheet.create({
  root: { flex: 1, minHeight: 0, minWidth: 0 },
  header: {
    flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', padding: space.sm,
    borderBottomWidth: StyleSheet.hairlineWidth,
  },
  peer: { minWidth: 0, flexShrink: 1, minHeight: target, flexDirection: 'row', alignItems: 'center',
    gap: space.sm, paddingHorizontal: space.sm, borderRadius: space.md },
  compactPeer: { gap: space.xs, paddingHorizontal: 0 },
  feed: { paddingVertical: space.md, paddingHorizontal: isIOS ? space.md : space.lg },
  empty: { flex: 1, justifyContent: 'center', alignItems: 'center', paddingHorizontal: space.xxl, gap: space.lg },
  badge: { width: 64, height: 64, borderRadius: 32, alignItems: 'center', justifyContent: 'center' },
  text: { textAlign: 'center' },
  error: { paddingHorizontal: space.lg, paddingTop: space.sm, alignItems: 'center' },
  action: { minHeight: target, justifyContent: 'center', alignSelf: 'center', alignItems: 'center' },
  link: { textAlign: 'center', fontWeight: '600' },
  jump: {
    ...layout.row, position: 'absolute', right: space.lg, bottom: space.sm, gap: space.xs,
    justifyContent: 'center', minWidth: target, minHeight: target, paddingHorizontal: 10,
    borderRadius: target / 2, borderWidth: StyleSheet.hairlineWidth,
  },
  count: { fontWeight: '600', fontVariant: ['tabular-nums'] },
})
