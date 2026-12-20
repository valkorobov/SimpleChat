import { Check, Ellipsis, X } from 'lucide-react-native'
import { memo, useCallback, useEffect, useRef, useState } from 'react'
import { Platform, Pressable, StyleSheet, Text, View, type TextInstance, type ViewInstance } from 'react-native'
import type { Message } from '../../api/chat'
import type { Pending } from '../../sync/outbox'
import { useTheme } from '../../ui/theme'
import { IconButton } from '../../ui/controls'
import { Attachment } from '../media/Attachment'
import { StickerBubble } from '../media/Picker'
import { media } from '../media/strings'
import { LinkedText } from './Mentions'
import { dayLabel, emoji, strings, timeLabel } from './strings'

export type Row = Message | Pending
export type Actions = {
  onRetry: (id: string) => void
  onDiscard: (id: string) => void
}

const sentAt = (row: Row) => 'created_at' in row ? Date.parse(row.created_at) : row.createdAt

export const Bubble = memo(function Bubble({
  row, previous, mine, author, showAuthor, blocked, firstUnread, onRetry, onDiscard, track, onMenu, onReaction, onView, sessionId,
}: Actions & {
  row: Row
  previous?: Row
  mine: boolean
  author: string
  showAuthor: boolean
  blocked: boolean
  firstUnread: boolean
  track: (seq: string, node: TextInstance | null) => void
  onMenu: (id: string) => void
  onView: (id: string) => void
  sessionId: string
  onReaction: (id: string, emoji: string, add: boolean) => Promise<void>
}) {
  const { colors } = useTheme()
  const timestamp = sentAt(row)
  const newDay = !previous || new Date(timestamp).toDateString() !== new Date(sentAt(previous)).toDateString()
  const time = timeLabel(timestamp)
  const pending: Pending | null = 'status' in row ? row : null
  const message = 'message_id' in row ? row : undefined
  const deleted = !!message?.deleted_at
  const sticker = message?.sticker_id || (pending?.media?.kind === 'sticker' && pending.media.sticker_id)
  const label = deleted ? strings.deleted : row.text || (sticker ? media.sticker : message?.attachment?.name ||
    (pending?.media && pending.media.kind !== 'sticker' ? pending.media.name : ''))
  const edited = !deleted && !!message?.edited_at
  const [failed, setFailed] = useState(false)
  const canAct = !!message && !deleted && (!blocked || mine || message.reactions?.some(value => value.mine))
  const bubble = useRef<ViewInstance>(null)
  const open = useCallback(() => {
    if (canAct && message) onMenu(message.message_id)
  }, [message, onMenu, canAct])
  useEffect(() => {
    if (Platform.OS !== 'web' || !canAct || !bubble.current) return
    const node = bubble.current as unknown as HTMLElement
    function menu(event: Event) {
      event.preventDefault()
      open()
    }
    function key(event: KeyboardEvent) {
      if (event.key === 'F10' && event.shiftKey) menu(event)
    }
    node.addEventListener('contextmenu', menu)
    node.addEventListener('keydown', key)
    return () => {
      node.removeEventListener('contextmenu', menu)
      node.removeEventListener('keydown', key)
    }
  }, [canAct, open])
  const retryable = pending?.status === 'failed' || pending?.status === 'offline'
  const status = pending ? strings[pending.status] : mine && !deleted ? strings.sent : undefined
  const seq = deleted ? undefined : message?.created_seq
  const textRef = useCallback((node: TextInstance | null) => {
    if (seq) track(seq, node)
  }, [seq, track])

  return (
    <View style={styles.item}>
      {newDay && (
        <Text style={[styles.caption, styles.day, { color: colors.secondary }]}>
          {dayLabel(timestamp)}
        </Text>
      )}
      {firstUnread && (
        <View style={styles.unread}>
          <View style={[styles.rule, { backgroundColor: colors.accent }]} />
          <Text style={[styles.caption, { color: colors.accent }]}>{strings.unread}</Text>
          <View style={[styles.rule, { backgroundColor: colors.accent }]} />
        </View>
      )}
      <View style={[styles.message, { alignSelf: mine ? 'flex-end' : 'flex-start' }]}>
        <View style={{ flexDirection: mine ? 'row-reverse' : 'row', alignItems: 'center' }}>
          <Pressable
            ref={bubble}
            accessible={!message?.attachment}
            accessibilityLabel={[author, label, edited && strings.edited, time, status].filter(Boolean).join(', ')}
            onLongPress={canAct && Platform.OS !== 'web' ? open : undefined}
            accessibilityActions={canAct ? [{ name: 'menu', label: strings.menu }] : undefined}
            onAccessibilityAction={event => { if (event.nativeEvent.actionName === 'menu') open() }}
            tabIndex={canAct ? 0 : -1}
            style={[
              styles.bubble,
              mine ? { backgroundColor: colors.sent, borderBottomRightRadius: 4 }
                : { backgroundColor: colors.surface, borderBottomLeftRadius: 4 },
            ]}
          >
            {showAuthor && <Text numberOfLines={1} style={{ width: '100%', color: colors.accent,
              fontSize: 14, fontWeight: '600', marginBottom: 4 }}>{author}</Text>}
            {!deleted && !!sticker && <StickerBubble id={sticker} sessionId={sessionId} />}
            {!deleted && !!message?.attachment && <Attachment row={message} sessionId={sessionId} open={onView} />}
            {(deleted || !!row.text || (!!pending?.media && !sticker)) &&
              <Text ref={textRef} selectable style={[styles.body, { color: deleted ? colors.secondary : colors.text }]}>
                {deleted ? strings.deleted : <LinkedText text={label} mentions={row.mentions} />}
              </Text>}
            <View style={styles.meta}>
              {pending && (
                <Text
                  accessibilityLiveRegion="polite"
                  style={[styles.caption, { color: retryable ? colors.danger : colors.secondary }]}
                >
                  {status}
                </Text>
              )}
              {edited && <Text style={[styles.caption, { color: colors.secondary }]}>{strings.edited}</Text>}
              <Text ref={!deleted && !row.text ? textRef : undefined} style={[styles.caption, { color: colors.secondary }]}>{time}</Text>
              {mine && !pending && !deleted && <Check size={16} color={colors.accent} />}
            </View>
          </Pressable>
          {!!canAct && <IconButton label={strings.menu} icon={Ellipsis} onPress={open} />}
        </View>
        {!deleted && !!message?.reactions?.length && <View style={{ flexDirection: 'row', flexWrap: 'wrap',
          justifyContent: mine ? 'flex-end' : 'flex-start', gap: 4 }}>
          {message.reactions.map(value => {
            const label = emoji[value.emoji_id] + ' ' + value.count
            return <Pressable key={value.emoji_id} accessibilityLabel={label} accessibilityRole="button"
              accessibilityState={{ selected: value.mine }} disabled={blocked && !value.mine}
              onPress={() => {
                setFailed(false)
                void onReaction(message.message_id, value.emoji_id, !value.mine).catch(() => setFailed(true))
              }}
              style={{ justifyContent: 'center', minHeight: 44, minWidth: 44 }}>
              <View style={{ flexDirection: 'row', gap: 4, paddingHorizontal: 10, paddingVertical: 5,
                borderRadius: 16, alignItems: 'center', backgroundColor: value.mine ? colors.sent : colors.reaction }}>
                <Text style={{ color: colors.text, fontSize: 15 }}>{label}</Text>
                {value.mine && <Check color={colors.accent} size={14} />}
              </View>
            </Pressable>
          })}
        </View>}
        {!deleted && failed && <Text accessibilityRole="alert" style={{ color: colors.danger }}>{strings.reactionFailed}</Text>}
        {pending && pending.status !== 'sending' && (
          <View style={styles.actions}>
            {retryable && !blocked && (
              <Pressable
                accessibilityRole="button"
                onPress={() => onRetry(pending.id)}
                style={styles.action}
              >
                <Text style={[styles.retry, { color: colors.accent }]}>{strings.retry}</Text>
              </Pressable>
            )}
            <Pressable
              accessibilityRole="button"
              accessibilityLabel={strings.discard}
              onPress={() => onDiscard(pending.id)}
              style={styles.action}
            >
              <X size={20} color={colors.secondary} />
            </Pressable>
          </View>
        )}
      </View>
    </View>
  )
})

const styles = StyleSheet.create({
  item: { width: '100%', maxWidth: 840, alignSelf: 'center', marginVertical: 4 },
  day: { alignSelf: 'center', fontWeight: '600', paddingVertical: 12 },
  unread: { flexDirection: 'row', alignItems: 'center', gap: 12, marginVertical: 12 },
  rule: { flex: 1, height: StyleSheet.hairlineWidth },
  message: { maxWidth: '84%' },
  bubble: {
    flexShrink: 1, borderRadius: 16, paddingHorizontal: 12, paddingVertical: 8,
    flexDirection: 'row', flexWrap: 'wrap', alignItems: 'flex-end', columnGap: 8,
  },
  body: { maxWidth: '100%', fontSize: 16, lineHeight: 22 },
  meta: {
    marginLeft: 'auto', flexDirection: 'row', maxWidth: '100%', flexWrap: 'wrap',
    gap: 4, alignItems: 'center', justifyContent: 'flex-end',
  },
  caption: { fontSize: 13, lineHeight: 18 },
  actions: { flexDirection: 'row', justifyContent: 'flex-end', alignItems: 'center', gap: 8 },
  action: { minHeight: 44, minWidth: 44, alignItems: 'center', justifyContent: 'center' },
  retry: { fontSize: 16, lineHeight: 22, fontWeight: '600' },
})
