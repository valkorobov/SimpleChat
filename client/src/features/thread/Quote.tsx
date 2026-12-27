import { X } from 'lucide-react-native'
import { Pressable, StyleSheet, View } from 'react-native'
import type { Chat, Reply } from '../../api/chat'
import { AppText, IconButton } from '../../ui/controls'
import { space, target } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import { groups } from '../groups/strings'
import { media } from '../media/strings'
import { strings } from './strings'

export function replyAuthor(quote: Reply | undefined, accountId: string, chat: Chat) {
  if (!quote || 'deleted_at' in quote) return ''
  if (quote.sender_id === accountId) return strings.me
  return quote.author?.display_name || chat.peer?.display_name || groups.member
}

export function quoteExcerpt(quote?: Reply) {
  if (!quote) return strings.unavailable
  if ('deleted_at' in quote) return strings.deleted
  const text = quote.text.replace(/\s+/gu, ' ').trim()
  return text || (quote.kind === 'text' ? '…' : media[quote.kind])
}

// A quote is plain text, including when its source contains a link or another reply.
function QuoteText({ author, text }: { author: string; text: string }) {
  const { colors } = useTheme()
  return <View style={[styles.fragment, { borderLeftColor: author ? colors.accent : colors.outline }]}>
    {!!author && <AppText variant="caption" numberOfLines={1}
      style={{ fontWeight: '600' }}>{author}</AppText>}
    <AppText variant="callout" numberOfLines={1} tone={author ? 'text' : 'secondary'}>{text}</AppText>
  </View>
}

export function ReplyPreview({ quote, author, cancel, sendWithoutReply }: {
  quote?: Reply; author: string; cancel: () => void; sendWithoutReply?: () => void
}) {
  const removed = quote && 'deleted_at' in quote
  return <View testID="reply-preview" accessibilityLiveRegion="polite" style={styles.preview}>
    <QuoteText author={author} text={quoteExcerpt(quote)} />
    {removed && sendWithoutReply ?
      <Pressable accessibilityRole="button" onPress={sendWithoutReply} style={styles.remove}>
        <AppText tone="accent" variant="callout" style={{ fontWeight: '600' }}>{strings.sendWithoutReply}</AppText>
      </Pressable> : removed ?
      <Pressable accessibilityRole="button" accessibilityLabel={strings.removeQuote} onPress={cancel}
        style={styles.remove}>
        <AppText tone="accent" variant="callout" style={{ fontWeight: '600' }}>{strings.removeQuote}</AppText>
      </Pressable> :
      <IconButton icon={X} symbol="xmark.circle.fill" label={strings.cancelReply} onPress={cancel} />}
    {!!removed && !!sendWithoutReply &&
      <IconButton icon={X} symbol="xmark.circle.fill" label={strings.removeQuote} onPress={cancel} />}
  </View>
}

export function Quote({ sourceId, quote, author, jump, onLongPress }: {
  sourceId: string; quote?: Reply; author: string; jump?: (id: string, sourceId: string) => void
  onLongPress?: () => void
}) {
  const { colors } = useTheme()
  const text = quoteExcerpt(quote)
  const content = <QuoteText author={author} text={text} />
  const testID = 'reply-quote-' + sourceId
  if (!jump || !quote || 'deleted_at' in quote) {
    return <View testID={testID} style={[styles.quote,
      quote && !('deleted_at' in quote) && { backgroundColor: colors.reaction }]}>{content}</View>
  }
  return <Pressable nativeID={testID} testID={testID} accessibilityRole="button" accessibilityLabel={strings.jumpToReply(author, text)}
    onPress={() => jump(quote.message_id, sourceId)} onLongPress={onLongPress}
    style={({ pressed }) => [styles.quote, { backgroundColor: pressed ? colors.selected : colors.reaction }]}>
    {content}
  </Pressable>
}

const styles = StyleSheet.create({
  preview: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: space.sm },
  remove: { minHeight: target, maxWidth: '48%', justifyContent: 'center' },
  fragment: { flexShrink: 1, minWidth: 0, borderLeftWidth: 3, paddingLeft: space.sm },
  quote: { maxWidth: '100%', minHeight: target, justifyContent: 'center', paddingHorizontal: space.sm,
    paddingVertical: space.xs, marginBottom: space.xs, borderRadius: space.sm },
})
