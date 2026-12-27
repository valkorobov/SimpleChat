import { useCallback, useRef, useState, useSyncExternalStore } from 'react'
import { StyleSheet, View, type ViewInstance } from 'react-native'
import type { Chat, History } from '../../api/chat'
import { mediaCache } from '../../storage/media'
import { outgoingStatus } from '../../sync/read'
import { AppText } from '../../ui/controls'
import { target } from '../../ui/metrics'
import { useChatPane } from '../chatContext'
import { groups } from '../groups/strings'
import { SavedViewer } from '../media/Viewer'
import { SavedBubble } from '../thread/Bubble'
import { ReadOnlyComposer } from '../thread/Composer'
import { Feed } from '../thread/Feed'
import type { Anchor } from '../thread/geometry'
import { replyAuthor } from '../thread/Quote'
import { strings } from '../thread/strings'
import { firstUnread, joins, newDay } from '../thread/timeline'
import { useFeedPosition } from '../thread/useFeedPosition'
import { local, savedPhoto, type PhotoSelection } from './content'
import { SavedAttachment } from './SavedAttachment'

export { ReadOnlyComposer }

const noop = () => {}

export function SavedFeed({ chat, accountId, history, positions }: {
  accountId: string; positions: Map<string, Anchor>
  chat: Chat; history: History
}) {
  const viewport = useRef<ViewInstance>(null)
  const { items } = history
  const { detailWidth } = useChatPane()
  const [available, setAvailable] = useState(0)
  const [selection, selectPhoto] = useState<PhotoSelection>()
  const revision = useSyncExternalStore(mediaCache.subscribe, mediaCache.revision, mediaCache.revision)
  const photo = savedPhoto(chat, history, selection, revision)
  const close = useCallback(() => selectPhoto(undefined), [])
  // Share the live feed's scroll anchor, never its measurement of read receipts.
  const position = useFeedPosition({
    membershipId: chat.membership_id, positions, rows: items,
    read: { viewport, pause: noop, ready: noop, schedule: noop },
  })
  const { divider, attach } = position
  const unread = BigInt(history.snapshot_seq) < BigInt(chat.last_event_seq) ? -1 : firstUnread(items, {
    count: chat.unread_count, last: chat.last_event_seq, read: chat.last_read_seq,
  }, accountId)
  return <View style={styles.fill} onLayout={event => setAvailable(event.nativeEvent.layout.height)}>
    <View style={styles.fill}>
      <Feed testID="offline-feed" position={position} rows={items} viewport={viewport}
        earlier={history.has_more ? <View style={styles.earlier}>
          <AppText variant="callout" tone="secondary" style={styles.hint}>{local.older}</AppText>
        </View> : undefined}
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
              <SavedAttachment width={detailWidth} row={item} chat={chat} revision={revision} open={selectPhoto} />} />
        }} />
    </View>
    <ReadOnlyComposer width={detailWidth} available={available} blocked={chat.blocked} />
    {photo && <SavedViewer chat={chat} accountId={accountId} row={photo} close={close} />}
  </View>
}

const styles = StyleSheet.create({
  fill: { flex: 1, minWidth: 0, minHeight: 0 },
  earlier: { minHeight: target, justifyContent: 'center', alignItems: 'center' },
  hint: { textAlign: 'center' },
})
