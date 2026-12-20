import { useHeaderHeight } from 'expo-router/react-navigation'
import { ArrowDown, ArrowLeft, Ellipsis, MessagesSquare } from 'lucide-react-native'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type RefObject } from 'react'
import { useSafeAreaInsets } from 'react-native-safe-area-context'
import {
  ActivityIndicator, FlatList, KeyboardAvoidingView, Platform, Pressable, StyleSheet, View, type ViewInstance,
} from 'react-native'
import type { Chat, Message } from '../../api/chat'
import type { Pending } from '../../sync/outbox'
import { isIPhone } from '../../platform/iphone'
import { PhoneToolbar } from './PhoneHeader'
import { Avatar } from '../../ui/Avatar'
import { AppText, IconButton } from '../../ui/controls'
import { nativeActions } from '../../ui/interactions'
import { layout, space, target } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { useTheme } from '../../ui/theme'
import { useChats, type MessageMode } from '../chatContext'
import { canModerate } from '../groups/permissions'
import { useMembers } from '../groups/useMembers'
import { groups } from '../groups/strings'
import { Bubble, type Actions } from './Bubble'
import type { Anchor } from './geometry'
import { firstUnread, joins, newDay, rowKey, timeline } from './timeline'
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
  const { show } = useChats()
  const { chat, onBack, error, onReload } = props
  const headerHeight = useHeaderHeight()
  const { top } = useSafeAreaInsets()
  const footer = useRef<ViewInstance>(null)
  const [available, setAvailable] = useState(0)
  const [choosing, setChoosing] = useState(false)
  return (
    <KeyboardAvoidingView
      style={[styles.root, { backgroundColor: colors.canvas, paddingTop: isIPhone ? headerHeight : 0 }]}
      keyboardVerticalOffset={Platform.OS === 'ios' && !isIPhone ? top : 0}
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
          <AppText accessibilityRole="header" variant="title" numberOfLines={1}>
            {chat.title}
          </AppText>
          <AppText variant="caption" tone="secondary" numberOfLines={1}>
            {chat.kind === 'group' ? groups.people(chat.members_count) : '@' + chat.peer?.username.replace(/^@/, '')}
          </AppText>
        </Pressable>
        <IconButton label={groups.chatInfo} icon={Ellipsis} onPress={() => show('chatInfo')} />
      </View>}
      {error && (
        <View style={[styles.error, { backgroundColor: colors.surface }]}>
          <AppText accessibilityRole="alert" tone="danger" style={styles.text}>{error}</AppText>
          <Pressable style={styles.action} accessibilityRole="button" onPress={onReload}>
            <AppText variant="callout" tone="accent" style={styles.link}>{strings.reload}</AppText>
          </Pressable>
        </View>
      )}
      <View style={styles.root} onLayout={event => setAvailable(event.nativeEvent.layout.height)}>
        <History {...props} footer={footer} active={props.active && (!choosing || chat.blocked)} />
        <View ref={footer} collapsable={false} testID="thread-footer">
          {chat.blocked ? <AppText tone="secondary" style={[styles.text, { backgroundColor: colors.surface,
            padding: space.lg }]}>{groups.noSending}</AppText> :
            <Composer available={available} onChoosing={setChoosing} getDraft={props.getDraft}
              subscribeDraft={props.subscribeDraft} onDraft={props.onDraft} onSend={props.onSend} />}
        </View>
      </View>
    </KeyboardAvoidingView>
  )
}

function History({
  messages, pending, chat, accountId, loading, error, hasMore, fetchingMore, snapshotSeq,
  onLoadMore, onRetry, onDiscard, positions, active, onRead, footer,
}: ThreadProps & { footer: RefObject<ViewInstance | null> }) {
  const { show, thread: { onChangeMessage }, session } = useChats()
  const [contextMenu, setContextMenu] = useState<string>()
  const onMenuVisible = useCallback((key: string, open: boolean) => {
    setContextMenu(current => open ? key : current === key ? undefined : current)
  }, [])
  const roster = useMembers(chat, nativeActions && chat.role === 'admin')
  const handlers = useRef({ onRetry, onDiscard, onChangeMessage })
  useLayoutEffect(() => { handlers.current = { onRetry, onDiscard, onChangeMessage } })
  const actions = useMemo(() => ({
    onMenu: (messageId: string, mode?: MessageMode) => show({ messageId, mode }),
    onView: (attachmentId: string) => show({ attachmentId }),
    onRetry: (id: string) => handlers.current.onRetry(id),
    onDiscard: (id: string) => handlers.current.onDiscard(id),
    onReaction: (id: string, emoji: string, add: boolean) =>
      handlers.current.onChangeMessage(id, { kind: 'reaction', emoji, add }),
  }), [show])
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
  const read = useReadPosition(active && !contextMenu && caughtUp && !seeking && !loading, onRead, footer)
  const { list, divider, pinned, away, attach, align, latest, beginDrag, seek, onScroll } = useFeedPosition({
    membershipId: chat.membership_id, positions, rows, read,
    loadEarlier: hasMore && !fetchingMore && !error ? onLoadMore : undefined,
  })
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

  if (!rows.length) {
    return (
      <View style={styles.empty}>
        {loading ? <ActivityIndicator accessibilityLabel={strings.loading} color={colors.accent} /> :
          !error && <>
            <View style={[styles.badge, { backgroundColor: colors.sent }]}>
              <SymbolIcon icon={MessagesSquare} symbol="bubble.left.and.bubble.right" size={28} color={colors.accent} />
            </View>
            <AppText tone="secondary" style={styles.text}>{strings.firstMessage}</AppText>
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
              disabled={fetchingMore}
              accessibilityRole="button"
              accessibilityLabel={strings.earlier}
              style={styles.action}
            >
              {fetchingMore ? <ActivityIndicator color={colors.accent} /> :
                <AppText variant="callout" tone="accent" style={styles.link}>{strings.earlier}</AppText>}
            </Pressable>
          ) : undefined}
          renderItem={({ item, index }) => {
            const mine = !('sender_id' in item) || item.sender_id === accountId
            return (
              <Bubble
                row={item}
                sessionId={session.session_id}
                day={newDay(item, rows[index - 1])}
                joinedAbove={joins(rows[index - 1], item, accountId, index === unreadIndex)}
                joinedBelow={joins(item, rows[index + 1], accountId, index + 1 === unreadIndex)}
                attach={attach}
                mine={mine}
                moderate={!mine && nativeActions && 'sender_id' in item && canModerate(chat, item.sender_id,
                  roster.role === 'admin' ? roster.data?.items : undefined)}
                onMenuVisible={onMenuVisible}
                blocked={chat.blocked}
                author={mine ? strings.me : ('author' in item && item.author?.display_name) || chat.peer?.display_name || groups.member}
                showAuthor={chat.kind === 'group' && !mine}
                divider={index === unreadIndex ? divider : undefined}
                track={read.track}
                {...actions}
              />
            )
          }}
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
  feed: { paddingVertical: space.md, paddingHorizontal: isIPhone ? space.md : space.lg },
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
