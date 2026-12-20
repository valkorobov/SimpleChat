import { Check, X } from 'lucide-react-native'
import { memo, useCallback } from 'react'
import { Pressable, StyleSheet, Text, View, type TextInstance } from 'react-native'
import type { Message } from '../../api/chat'
import type { Pending } from '../../sync/outbox'
import { useTheme } from '../../ui/theme'
import { dayLabel, strings, timeLabel } from './strings'

export type Row = Message | Pending
export type Actions = {
  onRetry: (id: string) => void
  onDiscard: (id: string) => void
}

const sentAt = (row: Row) => 'created_at' in row ? Date.parse(row.created_at) : row.createdAt

export const Bubble = memo(function Bubble({
  row, previous, mine, author, showAuthor, blocked, firstUnread, onRetry, onDiscard, track,
}: Actions & {
  row: Row
  previous?: Row
  mine: boolean
  author: string
  showAuthor: boolean
  blocked: boolean
  firstUnread: boolean
  track: (seq: string, node: TextInstance | null) => void
}) {
  const { colors } = useTheme()
  const timestamp = sentAt(row)
  const newDay = !previous || new Date(timestamp).toDateString() !== new Date(sentAt(previous)).toDateString()
  const time = timeLabel(timestamp)
  const pending: Pending | null = 'status' in row ? row : null
  const retryable = pending?.status === 'failed' || pending?.status === 'offline'
  const status = pending ? strings[pending.status] : mine ? strings.sent : undefined
  const seq = 'created_seq' in row ? row.created_seq : undefined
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
        <View
          accessible
          accessibilityLabel={[author, row.text, time, status].filter(Boolean).join(', ')}
          style={[
            styles.bubble,
            mine ? { backgroundColor: colors.sent, borderBottomRightRadius: 4 }
              : { backgroundColor: colors.surface, borderBottomLeftRadius: 4 },
          ]}
        >
          {showAuthor && <Text numberOfLines={1} style={{ width: '100%', color: colors.accent,
            fontSize: 14, fontWeight: '600', marginBottom: 4 }}>{author}</Text>}
          <Text ref={textRef} selectable style={[styles.body, { color: colors.text }]}>{row.text}</Text>
          <View style={styles.meta}>
            {pending && (
              <Text
                accessibilityLiveRegion="polite"
                style={[styles.caption, { color: retryable ? colors.danger : colors.secondary }]}
              >
                {status}
              </Text>
            )}
            <Text style={[styles.caption, { color: colors.secondary }]}>{time}</Text>
            {mine && !pending && <Check size={16} color={colors.accent} />}
          </View>
        </View>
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
    borderRadius: 16, paddingHorizontal: 12, paddingVertical: 8,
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
