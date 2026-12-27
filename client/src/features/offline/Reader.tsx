import { Archive, ChevronLeft, RefreshCw, Search, WifiOff } from 'lucide-react-native'
import { useHeaderHeight } from 'expo-router/react-navigation'
import { useCallback, useContext, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { FlatList, Pressable, StyleSheet, View, useWindowDimensions, type ViewInstance } from 'react-native'
import type { Chat, ChatList, History } from '../../api/chat'
import { isIPad } from '../../platform/apple'
import { mediaCache } from '../../storage/media'
import { outgoingStatus } from '../../sync/read'
import { AppText, Center, Field, IconButton, Loading, Separator, Spinner } from '../../ui/controls'
import { layout, space, target } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { sidebarWidth } from '../chatLayout'
import { SavedConversationRow } from '../conversations/ConversationRow'
import { groups } from '../groups/strings'
import { SavedViewer } from '../media/Viewer'
import { SavedBubble } from '../thread/Bubble'
import type { Anchor } from '../thread/geometry'
import { replyAuthor } from '../thread/Quote'
import { strings } from '../thread/strings'
import { firstUnread, joins, newDay, rowKey } from '../thread/timeline'
import { useFeedPosition } from '../thread/useFeedPosition'
import { local, savedChats, savedPhoto, savedSelection, type PhotoSelection } from './content'
import { MediaOwner } from './MediaOwner'
import { SavedAttachment } from './SavedAttachment'

type Props = {
  list: ChatList
  accountId: string
  selected?: Chat
  onSelect: (chat?: Chat) => void
  history?: History
  loading: boolean
  checkedAt: number
  refreshing: boolean
  onRetry: () => void
  onForget?: () => void
  positions: Map<string, Anchor>
}

// There is deliberately no authenticated session, query client or router in
// this branch. Only the session gate can promote a selection to a live chat.
export function Reader({ list, accountId, selected, onSelect, history, loading, checkedAt,
  refreshing, onRetry, onForget, positions }: Props) {
  const { colors } = useTheme()
  const { width, fontScale } = useWindowDimensions()
  const [available, setAvailable] = useState<number>()
  const sidebar = sidebarWidth(isIPad ? 'ipad' : 'phone', available ?? width, false, fontScale)
  const [archive, setArchive] = useState(false)
  const [query, setQuery] = useState('')
  const rows = useMemo(() => savedChats(list, archive, query), [list, archive, query])
  const active = useMemo(() => savedSelection(list, selected, history), [list, selected, history])
  const chat = active?.chat
  const archiveIndex = !archive && query.trim() ? rows.findIndex(item => item.archived) : -1
  const back = () => onSelect()
  return <View style={styles.fill} testID="offline-reader" onLayout={event => setAvailable(event.nativeEvent.layout.width)}>
    <View style={[styles.status, { backgroundColor: colors.surface }]}>
      {refreshing ? <Spinner color={colors.secondary} /> :
        <SymbolIcon icon={WifiOff} symbol="wifi.slash" color={colors.secondary} size={18} />}
      <View style={styles.grow}>
        <AppText accessibilityLiveRegion="polite" variant="callout">{refreshing ? local.refreshing : local.offline}</AppText>
        <AppText variant="caption" tone="secondary">{local.checked(checkedAt)}</AppText>
      </View>
      {!refreshing && <Pressable testID="offline-retry" accessibilityRole="button" accessibilityLabel={local.retry}
        onPress={onRetry} style={({ pressed }) => [layout.icon, pressed && { backgroundColor: colors.pressed }]}>
        <SymbolIcon icon={RefreshCw} symbol="arrow.clockwise" color={colors.accent} size={21} />
      </Pressable>}
    </View>
    <Separator />
    <View style={[styles.fill, { flexDirection: 'row' }]}>
      {(!!sidebar || !chat) && <View testID="offline-list" style={sidebar ? {
        width: sidebar, borderRightWidth: StyleSheet.hairlineWidth, borderRightColor: colors.divider,
      } : styles.fill}>
        <View style={styles.heading}>
          {archive && <IconButton label={ru.back} icon={ChevronLeft} symbol="chevron.backward"
            onPress={() => setArchive(false)} />}
          <AppText accessibilityRole="header" variant="title" style={styles.grow}>{archive ? groups.archive : ru.chats}</AppText>
          {!archive && list.items.some(item => item.archived && !item.hidden) &&
            <IconButton label={groups.archive} icon={Archive} symbol="archivebox" onPress={() => setArchive(true)} />}
        </View>
        <View style={{ paddingHorizontal: space.md, paddingBottom: space.sm }}>
          <Field search accessibilityLabel={ru.chatSearch} placeholder={ru.searchPlaceholder}
            autoCapitalize="none" autoCorrect={false} value={query} onChangeText={setQuery} icon={Search}
            symbol="magnifyingglass" clearButtonMode="while-editing" returnKeyType="search" />
        </View>
        <FlatList key={archive ? 'archive' : 'list'} data={rows} keyExtractor={item => item.membership_id}
          keyboardShouldPersistTaps="handled" keyboardDismissMode="on-drag" automaticallyAdjustKeyboardInsets
          ListEmptyComponent={<Center text={query.trim() ? ru.noMatches : archive ? groups.archiveEmpty : ru.noChats} />}
          renderItem={({ item, index }) => <>
            {index === archiveIndex && <AppText accessibilityRole="header" variant="headline"
              style={{ padding: space.lg }}>{groups.archive}</AppText>}
            <SavedConversationRow item={item} accountId={accountId} select={onSelect} wide={!!sidebar}
              listWidth={sidebar || available || width} selected={chat?.membership_id === item.membership_id} />
          </>} />
        {!refreshing && !!onForget && <Pressable testID="offline-forget" accessibilityRole="button"
          onPress={onForget} style={({ pressed }) => [styles.action, pressed && { backgroundColor: colors.pressed }]}>
          <AppText variant="callout" tone="accent">{local.forget}</AppText>
        </Pressable>}
      </View>}
      {chat ? <View style={styles.fill} testID="offline-thread" onAccessibilityEscape={back}>
        <View style={styles.heading}>
          {!sidebar && <IconButton label={ru.back} icon={ChevronLeft} symbol="chevron.backward" onPress={back} />}
          <AppText accessibilityRole="header" numberOfLines={1} variant="headline" style={styles.grow}>{chat.title}</AppText>
        </View>
        <Separator />
        {active.history?.items.length
          ? <SavedFeed key={chat.membership_id} chat={chat} history={active.history} positions={positions} accountId={accountId} />
          : loading ? <Loading text={strings.loading} fill /> : <Center text={active.history ? ru.noMessages : local.missing} />}
      </View> : sidebar ? <Center text={ru.choose} /> : null}
    </View>
  </View>
}

const noop = () => {}

export function WaitingHistory({ chat, accountId, history, positions, checkedAt, refreshing, onRetry }:
  Pick<Props, 'accountId' | 'positions' | 'checkedAt' | 'refreshing' | 'onRetry'> & { chat: Chat; history: History }) {
  const top = useHeaderHeight()
  const access = useContext(MediaOwner)
  return <View style={[styles.fill, { paddingTop: top }]} testID="waiting-history">
    <View style={styles.status}>
      <View style={styles.grow}>
        <AppText variant="callout">{refreshing ? local.refreshing : local.offline}</AppText>
        <AppText variant="caption" tone="secondary">{local.checked(checkedAt)}</AppText>
      </View>
      {!refreshing && <IconButton label={local.retry} icon={RefreshCw} symbol="arrow.clockwise" onPress={onRetry} />}
    </View>
    <Separator />
    <MediaOwner.Provider value={access && { owner: access.owner, readOnly: true }}>
      <SavedFeed chat={chat} accountId={accountId} history={history} positions={positions} />
    </MediaOwner.Provider>
  </View>
}

function SavedFeed({ chat, accountId, history, positions }: Pick<Props, 'accountId' | 'positions'> & {
  chat: Chat; history: History
}) {
  const viewport = useRef<ViewInstance>(null)
  const { items } = history
  const [target, setTarget] = useState<PhotoSelection>()
  const revision = useSyncExternalStore(mediaCache.subscribe, mediaCache.revision, mediaCache.revision)
  const photo = savedPhoto(chat, history, target, revision)
  const close = useCallback(() => setTarget(undefined), [])
  // Share the live feed's scroll anchor, never its measurement of read receipts.
  const { list, divider, attach, align, beginDrag, onScroll } = useFeedPosition({
    membershipId: chat.membership_id, positions, rows: items,
    read: { viewport, pause: noop, ready: noop, schedule: noop },
  })
  const unread = BigInt(history.snapshot_seq) < BigInt(chat.last_event_seq) ? -1 : firstUnread(items, {
    count: chat.unread_count, last: chat.last_event_seq, read: chat.last_read_seq,
  }, accountId)
  return <View ref={viewport} collapsable={false} style={styles.fill}>
    <FlatList ref={list} data={items} keyExtractor={rowKey} initialNumToRender={52} maxToRenderPerBatch={50}
      contentContainerStyle={{ padding: space.md }} scrollEventThrottle={16}
      onScroll={onScroll} onScrollBeginDrag={beginDrag} onLayout={align} onContentSizeChange={align}
      onScrollToIndexFailed={({ index, averageItemLength }) =>
        list.current?.scrollToOffset({ offset: index * averageItemLength, animated: false })}
      ListHeaderComponent={history.has_more ? <AppText variant="callout" tone="secondary"
        style={{ textAlign: 'center' }}>{local.older}</AppText> : undefined}
      renderItem={({ item, index }) => {
        if (!('message_id' in item)) return null
        const mine = item.sender_id === accountId
        return <SavedBubble row={item} attach={attach} mine={mine} day={newDay(item, items[index - 1])}
          joinedAbove={joins(items[index - 1], item, accountId, index === unread)}
          joinedBelow={joins(item, items[index + 1], accountId, index + 1 === unread)}
          divider={index === unread ? divider : undefined}
          author={mine ? strings.me : item.author?.display_name || chat.peer?.display_name || groups.member}
          quoteAuthor={replyAuthor(item.reply_to ?? undefined, accountId, chat)}
          receipt={outgoingStatus(chat, item, accountId)} showAuthor={!mine && chat.kind === 'group'}
          attachment={!item.deleted_at && item.kind !== 'text' &&
            <SavedAttachment row={item} chat={chat} revision={revision} open={setTarget} />} />
      }} />
    {photo && <SavedViewer chat={chat} accountId={accountId} row={photo} close={close} />}
  </View>
}

const styles = StyleSheet.create({
  fill: { flex: 1, minWidth: 0, minHeight: 0 },
  grow: { flex: 1, minWidth: 0 },
  status: { ...layout.row, paddingVertical: space.xs, paddingHorizontal: space.lg },
  heading: { ...layout.row, paddingHorizontal: space.md, paddingVertical: space.xs, gap: space.xs },
  action: { minHeight: target, justifyContent: 'center', alignItems: 'center' },
})
