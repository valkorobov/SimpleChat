import { Check, Clock, Ellipsis, RotateCw, TriangleAlert, X } from 'lucide-react-native'
import { memo, useCallback, useMemo, useRef, useState, type ReactNode, type RefObject } from 'react'
import { Platform, Pressable, StyleSheet, Text, View, type AccessibilityActionEvent, type TextInstance,
  type ViewInstance } from 'react-native'
import type { Message, Reply } from '../../api/chat'
import type { Pending } from '../../sync/outbox'
import type { OutgoingStatus } from '../../sync/read'
import { useTheme } from '../../ui/theme'
import { AppText, IconButton } from '../../ui/controls'
import { ContextActions, getCopyText, nativeActions } from '../../ui/interactions'
import type { ContextAction, MenuAnchor } from '../../ui/platformTypes'
import { useBrowserMenu } from '../../ui/useBrowserMenu'
import { layout, space, target, typography } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { isIOS } from '../../platform/apple'
import type { MessageMode } from '../chatContext'
import { ReadMark } from '../ReadMark'
import { canReplyTo, messageRights } from '../groups/permissions'
import { Attachment } from '../media/Attachment'
import { voiceAttachment } from '../voice/model'
import { Transcript } from '../voice/Transcript'
import { StickerImage, useSticker } from '../media/Picker'
import { LinkedText } from './LinkedText'
import { messageParts } from './links'
import { Quote, quoteExcerpt } from './Quote'
import { ForwardHeader, HeaderLine } from '../forwarding/Origins'
import type { Anchor } from './geometry'
import { SwipeToReply } from './SwipeToReply'
import { dayLabel, emoji, strings, timeLabel } from './strings'
import { rowKey, sentAt, type Row } from './timeline'

export type Actions = {
  onRetry: (id: string) => void
  onDiscard: (id: string) => void
}

type BubbleProps = Actions & {
  row: Row
  savedChat: boolean
  onSave?: (row: Message) => void
  canForward: boolean
  capture: (id: string) => Anchor
  canReply: boolean
  quote?: Reply
  quoteAuthor: string
  onReply: (messageId: string) => void
  onJump: (originalId: string, sourceId: string) => void
  onSendWithoutReply: (key: string) => void
  highlighted?: boolean
  day: boolean
  joinedAbove: boolean
  joinedBelow: boolean
  attach: (id: string, node: ViewInstance | null) => void
  mine: boolean
  receipt?: OutgoingStatus
  moderate: boolean
  author: string
  showAuthor: boolean
  blocked: boolean
  divider?: RefObject<ViewInstance | null>
  track: (seq: string, node: TextInstance | ViewInstance | null) => void
  onMenu: (id: string, mode?: MessageMode, anchor?: MenuAnchor) => void
  onMenuVisible: (id: string, open: boolean) => void
  onView: (id: string) => void
  sessionId: string
  transcriptViewport?: RefObject<ViewInstance | null>
  anchorExpansion?: (id: string) => void
  onReaction: (id: string, emoji: string, add: boolean) => Promise<void>
}

export const Bubble = memo(function Bubble(props: BubbleProps) {
  const { row } = props
  const pending = 'status' in row && row.media?.kind === 'sticker' ? row.media : undefined
  const id = 'message_id' in row ? row.sticker_id : pending?.sticker_id
  return id ? <StickerBubble {...props} id={id} pendingLabel={pending?.label} /> : <BubbleContent {...props} />
})

function bubbleShape(mine: boolean, joinedAbove: boolean, joinedBelow: boolean) {
  return mine
    ? { borderTopRightRadius: joinedAbove ? 6 : 18, borderBottomRightRadius: joinedBelow ? 6 : 10 }
    : { borderTopLeftRadius: joinedAbove ? 6 : 18, borderBottomLeftRadius: joinedBelow ? 6 : 10 }
}

function BubbleHeading({ day, timestamp, divider }: Pick<BubbleProps, 'day' | 'divider'> & { timestamp: number }) {
  const { colors } = useTheme()
  return <>
    {day && <AppText accessibilityRole="header" variant="caption" tone="secondary" style={styles.day}>
      {dayLabel(timestamp)}
    </AppText>}
    {divider && <View ref={divider} collapsable={false} style={styles.unread}>
      <View style={[styles.rule, { backgroundColor: colors.accent }]} />
      <AppText accessibilityRole="header" variant="caption" tone="accent" style={styles.divider}>
        {strings.unread}
      </AppText>
      <View style={[styles.rule, { backgroundColor: colors.accent }]} />
    </View>}
  </>
}

function BubbleRow({ row, day, divider, attach, joinedAbove, mine, label, children, below }:
  Pick<BubbleProps, 'row' | 'day' | 'divider' | 'attach' | 'joinedAbove' | 'mine'> & {
    label?: string; children: ReactNode; below?: ReactNode
  }) {
  const key = rowKey(row)
  const cellRef = useCallback((node: ViewInstance | null) => attach(key, node), [attach, key])
  return <View style={[styles.item, { paddingTop: joinedAbove ? 3 : 10 }]}>
    {(day || divider) && <BubbleHeading day={day} timestamp={sentAt(row)} divider={divider} />}
    <View ref={cellRef} collapsable={false} testID={'message-' + key}
      accessible={label ? true : undefined} accessibilityLabel={label}
      style={[styles.message, { alignSelf: mine ? 'flex-end' : 'flex-start' }]}>
      <View {...(Platform.OS === 'web' && { dataSet: { sc: 'message' } })}
        style={{ flexDirection: mine ? 'row-reverse' : 'row', alignItems: 'center' }}>
        {children}
      </View>
      {below}
    </View>
  </View>
}

function Timestamp({ time, receipt, edited }: { time: string; receipt?: OutgoingStatus; edited: boolean }) {
  return <>
    {edited && <AppText variant="caption" tone="secondary">{strings.edited}</AppText>}
    <View style={styles.status}>
      <AppText variant="caption" tone="secondary" style={styles.time}>{time}</AppText>
      {receipt && <ReadMark status={receipt} />}
    </View>
  </>
}

function Reactions({ values, mine, blocked, react }: {
  values: NonNullable<Message['reactions']>; mine: boolean; blocked?: boolean
  react?: (id: string, add: boolean) => void
}) {
  const { colors } = useTheme()
  return <View style={[styles.reactions, { justifyContent: mine ? 'flex-end' : 'flex-start' }]}>
    {values.map(value => {
      const label = emoji[value.emoji_id] + ' ' + value.count
      const chip = (pressed: boolean) => <View style={[styles.reaction, {
        backgroundColor: pressed ? colors.pressed : value.mine ? colors.selected : colors.surface,
        borderColor: value.mine ? colors.accent : colors.outline,
      }]}>
        <AppText variant="callout" style={styles.time}>{label}</AppText>
        {value.mine && <SymbolIcon icon={Check} symbol="checkmark" color={colors.accent} size={13} bold />}
      </View>
      if (!react) return <View key={value.emoji_id} style={styles.action}>{chip(false)}</View>
      return <Pressable key={value.emoji_id} accessibilityLabel={label} accessibilityRole="button"
        accessibilityState={{ selected: value.mine }} disabled={blocked && !value.mine}
        aria-pressed={Platform.OS === 'web' ? value.mine : undefined}
        onPress={() => react(value.emoji_id, !value.mine)}
        style={styles.action}>
        {({ pressed }) => chip(pressed)}
      </Pressable>
    })}
  </View>
}

// Keep the cold reader independent from network-backed sticker/attachment
// components and all live actions, including link presses and VoiceOver menus.
export const SavedBubble = memo(function SavedBubble({
  row, day, divider, attach, joinedAbove, joinedBelow, mine, author, showAuthor, quoteAuthor, receipt, attachment,
}: Pick<BubbleProps, 'day' | 'divider' | 'attach' | 'joinedAbove' | 'joinedBelow' | 'mine' | 'author' |
    'showAuthor' | 'quoteAuthor' | 'receipt'> & {
  row: Message; attachment?: ReactNode
}) {
  const { colors } = useTheme()
  const time = timeLabel(sentAt(row))
  const deleted = !!row.deleted_at
  const edited = !deleted && !!row.edited_at
  const text = deleted ? strings.deleted : row.text
  const quote = !deleted && row.reply_to
  const reactions = !deleted && row.reactions?.length ? row.reactions : undefined
  const description = [author, row.forwarded_from?.author_display_name, quote && quoteAuthor, quote && quoteExcerpt(quote),
    text, edited && strings.edited, time, receipt && strings[receipt],
    reactions?.map(value => emoji[value.emoji_id] + ' ' + value.count).join(', ')].filter(Boolean).join(', ')
  return <BubbleRow row={row} day={day} divider={divider} attach={attach} joinedAbove={joinedAbove} mine={mine}
    label={attachment ? undefined : description} below={reactions && <Reactions values={reactions} mine={mine} />}>
    <SwipeToReply>
      <View style={[styles.bubble, bubbleShape(mine, joinedAbove, joinedBelow),
        { backgroundColor: mine ? colors.sent : colors.surface }]}>
        {showAuthor && !joinedAbove && <AppText numberOfLines={1} variant="callout" style={styles.author}>{author}</AppText>}
        {!deleted && row.forwarded_from && <HeaderLine author={row.forwarded_from.author_display_name} />}
        {quote && <Quote sourceId={row.message_id} quote={quote} author={quoteAuthor} />}
        {!deleted && !!attachment && <View style={styles.media}>{attachment}</View>}
        <View style={styles.line}>
          {!!text && <Text dynamicTypeRamp="body" style={[styles.body, { color: deleted ? colors.secondary : colors.text }]}>
            {deleted ? text : <LinkedText readOnly parts={messageParts(text, row.mentions)} />}
          </Text>}
          <View style={styles.meta}>
            <Timestamp time={time} edited={edited} receipt={receipt} />
          </View>
        </View>
      </View>
    </SwipeToReply>
  </BubbleRow>
})

// Only sticker messages subscribe to the pack. The accessible message and
// the visible image fallback use the same name throughout delivery.
function StickerBubble({ id, pendingLabel, ...props }: BubbleProps & { id: string; pendingLabel?: string }) {
  const sticker = useSticker(props.sessionId, id, pendingLabel)
  return <BubbleContent {...props} sticker={sticker} />
}

function BubbleContent({
  row, day, joinedAbove, joinedBelow, mine, receipt, author, showAuthor, blocked, divider, transcriptViewport, anchorExpansion,
  onRetry, onDiscard, track, attach, onMenu, onReaction, onView, sessionId, moderate, onMenuVisible,
  savedChat, onSave, canForward, capture, canReply, quote, quoteAuthor, onReply, onJump, onSendWithoutReply, highlighted, sticker,
}: BubbleProps & { sticker?: ReturnType<typeof useSticker> }) {
  const { colors } = useTheme()
  const key = rowKey(row)
  const time = timeLabel(sentAt(row))
  const pending: Pending | null = 'status' in row ? row : null
  const message = 'message_id' in row ? row : undefined
  const deleted = !!message?.deleted_at
  const label = deleted ? strings.deleted : pending?.forward ? 'Пересылка сообщения' : row.text || sticker?.label || (message?.attachment?.voice ? 'Голосовое сообщение' : message?.attachment?.name) ||
    (pending?.media && pending.media.kind !== 'sticker' ? pending.media.name : '')
  const edited = !deleted && !!message?.edited_at
  const [failed, setFailed] = useState(false)
  const rights = message && messageRights(message, mine, blocked, moderate)
  const reply = canReplyTo(message, blocked, canReply) ? () => onReply(key) : undefined
  const forward = canForward && message && !deleted ? () => onMenu(key, 'forward') : undefined
  const save = forward && message && onSave ? () => onSave(message) : undefined
  const canAct = !!rights && (rights.react || rights.edit || rights.remove || !!forward || !!reply || (rights.copy && !!getCopyText()))
  const bubble = useRef<ViewInstance>(null)
  const menuButton = useRef<ViewInstance>(null)
  const open = useCallback(() => {
    if (canAct && message) onMenu(message.message_id)
  }, [message, onMenu, canAct])
  const openActions = useBrowserMenu(bubble, canAct, anchor => onMenu(key, undefined, anchor))
  const retryable = pending?.status === 'failed' || pending?.status === 'offline'
  const replyDeleted = pending?.status === 'replyDeleted'
  const hasQuote = !deleted && !replyDeleted && !!(message?.reply_to || pending?.replyToId)
  const status = pending ? strings[pending.status] : receipt && strings[receipt]
  const parts = useMemo(() => deleted || !row.text ? [] : messageParts(row.text, row.mentions),
    [deleted, row.text, row.mentions])
  // Only an ungrouped paragraph exposes each inline link to VoiceOver. Keep
  // the author, time and menu together on the file button or the metadata.
  const linked = isIOS && parts.some(part => part.kind === 'link' || (part.kind === 'mention' && part.accountId))
  const separate = !!message?.forwarded_from || linked || (isIOS && hasQuote)
  const fileButton = isIOS && !!message?.attachment && !deleted
  const description = [author, !linked && (fileButton ? row.text : label), edited && strings.edited, time, status]
    .filter(Boolean).join(', ')
  const menu = canAct ? {
    accessibilityActions: [{ name: 'menu', label: strings.menu }, ...(reply ? [{ name: 'reply', label: strings.reply }] : []),
      ...(save ? [{ name: 'save', label: strings.saveToSaved }] : []),
      ...(forward ? [{ name: 'forward', label: 'Переслать' }] : [])],
    onAccessibilityAction: ({ nativeEvent }: AccessibilityActionEvent) => {
      if (nativeEvent.actionName === 'menu') open()
      if (nativeEvent.actionName === 'reply') reply?.()
      if (nativeEvent.actionName === 'save') save?.()
      if (nativeEvent.actionName === 'forward') forward?.()
    },
  } : undefined
  const seq = deleted ? undefined : message?.created_seq
  const contentRef = useCallback((node: TextInstance | ViewInstance | null) => {
    if (seq) track(seq, node)
  }, [seq, track])

  const shape = bubbleShape(mine, joinedAbove, joinedBelow)
  const action = canAct && Platform.OS !== 'web' ? open : undefined
  function react(id: string, add: boolean) {
    setFailed(false)
    void onReaction(key, id, add).catch(() => setFailed(true))
  }
  const commands: ContextAction[] = []
  if (nativeActions && message && rights && !deleted) {
    for (const [id, symbol] of Object.entries(emoji)) {
      const selected = !!message.reactions?.some(value => value.emoji_id === id && value.mine)
      if (blocked && !selected) continue
      commands.push({ id: (selected ? 'remove-' : 'add-') + id, title: strings.reaction(symbol, selected),
        reaction: symbol, selected, run: () => react(id, !selected) })
    }
    if (reply) commands.push({ id: 'reply', title: strings.reply, symbol: 'arrowshape.turn.up.left', run: reply })
    if (save) commands.push({ id: 'save', title: strings.saveToSaved, symbol: 'bookmark', run: save })
    if (forward) commands.push({ id: 'forward', title: 'Переслать', symbol: 'arrowshape.turn.up.right', run: forward })
    if (rights.copy) commands.push({ id: 'copy', title: strings.copy, symbol: 'doc.on.doc' })
    if (rights.edit) commands.push({ id: 'edit', title: strings.edit, symbol: 'pencil', run: () => onMenu(key, 'edit') })
    if (rights.remove) commands.push({ id: 'delete', title: savedChat ? strings.deleteSaved : strings.deleteForAll, symbol: 'trash',
      destructive: true, run: () => onMenu(key, 'delete') })
  }
  return (
    <BubbleRow row={row} day={day} divider={divider} attach={attach} joinedAbove={joinedAbove} mine={mine}
      below={<>
        {!deleted && !!message?.reactions?.length &&
          <Reactions values={message.reactions} mine={mine} blocked={blocked} react={react} />}
        {!deleted && failed && <AppText variant="callout" tone="danger" accessibilityRole="alert">{strings.reactionFailed}</AppText>}
        {pending && pending.status !== 'sending' && (
          <View style={styles.actions}>
            {(replyDeleted || (retryable && (!pending.replyToId || canReply))) && !blocked && (
              <Pressable
                accessibilityRole="button"
                onPress={() => replyDeleted ? onSendWithoutReply(pending.id) : onRetry(pending.id)}
                accessibilityLabel={replyDeleted ? strings.sendWithoutReply : strings.retry}
                style={({ pressed }) => [styles.action, styles.retry, pressed && { backgroundColor: colors.pressed }]}
              >
                <SymbolIcon icon={RotateCw} symbol="arrow.clockwise" color={colors.accent} size={17} />
                <AppText tone="accent" variant="callout" style={styles.emphasis}>
                  {replyDeleted ? strings.sendWithoutReply : strings.retry}
                </AppText>
              </Pressable>
            )}
            <Pressable
              accessibilityRole="button"
              accessibilityLabel={strings.discard}
              onPress={() => onDiscard(pending.id)}
              style={styles.action}
            >
              <SymbolIcon icon={X} symbol="xmark" size={18} color={colors.secondary} />
            </Pressable>
          </View>
        )}
      </>}>
      <SwipeToReply reply={isIOS && !message?.attachment?.voice ? reply : undefined}>
        <Pressable
          ref={bubble}
          collapsable={false}
          accessible={!separate && !message?.attachment}
          accessibilityLabel={fileButton || separate ? undefined : description}
          onLongPress={nativeActions ? undefined : action}
          {...(!separate && menu)}
          tabIndex={canAct ? 0 : -1}
          style={({ pressed }) => [styles.bubble, shape, {
            backgroundColor: highlighted ? colors.selected : pressed && action ? colors.pressed : mine ? colors.sent : colors.surface,
          }, highlighted && layout.focus, highlighted && { outlineColor: colors.focus, outlineOffset: isIOS ? -2 : 2 }]}
        >
          {!!commands.length && <ContextActions items={commands} copy={row.text}
            onVisible={visible => onMenuVisible(key, visible)} />}
          {showAuthor && !joinedAbove && <AppText aria-hidden={fileButton || separate} numberOfLines={1} variant="callout"
            style={styles.author}>{author}</AppText>}
          {!deleted && message?.forwarded_from && <ForwardHeader id={key} capture={capture}
            author={message.forwarded_from.author_display_name} />}
          {hasQuote && <Quote sourceId={key} quote={quote} author={quoteAuthor}
            jump={onJump} onLongPress={nativeActions ? undefined : action} />}
          {!deleted && !!(sticker || message?.attachment) && (
            <View ref={!row.text ? contentRef : undefined} collapsable={false} style={styles.media}>
              {sticker ? <StickerImage {...sticker} size={128} /> :
                message && <Attachment row={message} sessionId={sessionId} open={onView} onLongPress={action}
                  details={fileButton ? description : undefined} menu={isIOS ? menu : undefined} />}
            </View>
          )}
          {message && voiceAttachment(message) &&
            <Transcript row={message} viewport={transcriptViewport} onExpand={() => anchorExpansion?.(key)} />}
          <View style={styles.line} aria-hidden={fileButton && !linked}
            {...(separate && !linked && !fileButton && { accessible: true, accessibilityLabel: description, ...menu })}>
            {(deleted || !!pending?.forward || !!row.text || (!!pending?.media && !sticker)) &&
              <Text ref={contentRef} selectable={!nativeActions} dynamicTypeRamp="body"
                style={[styles.body, { color: deleted ? colors.secondary : colors.text }]}>
                {parts.length ? <LinkedText parts={parts} onLongPress={nativeActions ? undefined : action} /> : label}
              </Text>}
            <View style={styles.meta} aria-hidden={fileButton}
              {...(linked && !fileButton && { accessible: true, accessibilityLabel: description, ...menu })}>
              {pending && <View style={styles.status}>
                {retryable || replyDeleted
                  ? <SymbolIcon icon={TriangleAlert} symbol="exclamationmark.circle" color={colors.danger} size={15} />
                  : <SymbolIcon icon={Clock} symbol="clock" color={colors.secondary} size={14} />}
                <AppText accessibilityLiveRegion="polite" variant="caption" style={styles.statusText}
                  tone={retryable || replyDeleted ? 'danger' : 'secondary'}>{status}</AppText>
              </View>}
              <Timestamp time={time} edited={edited} receipt={receipt} />
            </View>
          </View>
        </Pressable>
      </SwipeToReply>
      {!!canAct && !isIOS && <IconButton ref={menuButton} label={strings.menu} icon={Ellipsis}
        onPress={() => openActions(menuButton.current)} />}
    </BubbleRow>
  )
}

const styles = StyleSheet.create({
  item: { width: '100%', maxWidth: 840, alignSelf: 'center' },
  day: { alignSelf: 'center', fontWeight: '600', paddingVertical: space.md },
  unread: { flexDirection: 'row', alignItems: 'center', gap: space.md, marginVertical: space.md },
  divider: { textAlign: 'center', fontWeight: '600', flexShrink: 1 },
  rule: { flex: 1, height: StyleSheet.hairlineWidth },
  message: { maxWidth: isIOS ? '82%' : '94%' },
  bubble: {
    flexShrink: 1, borderRadius: 18, paddingHorizontal: 13, paddingVertical: space.sm,
    minWidth: 0, maxWidth: Platform.OS === 'web' ? 640 : undefined,
    minHeight: Platform.OS === 'ios' ? target : undefined, justifyContent: 'center',
  },
  line: { flexDirection: 'row', flexWrap: 'wrap', alignItems: 'flex-end', columnGap: space.sm },
  author: { fontWeight: '600', marginBottom: 2 },
  media: { maxWidth: '100%' },
  body: { ...typography.body, maxWidth: '100%' },
  meta: {
    marginLeft: 'auto', flexDirection: 'row', maxWidth: '100%', flexWrap: 'wrap',
    gap: space.xs, alignItems: 'center', justifyContent: 'flex-end',
  },
  status: { flexDirection: 'row', gap: space.xs, maxWidth: '100%', alignItems: 'center' },
  statusText: { flexShrink: 1 },
  time: { fontVariant: ['tabular-nums'] },
  reactions: { flexDirection: 'row', flexWrap: 'wrap', gap: space.xs, marginHorizontal: space.xs },
  reaction: { flexDirection: 'row', gap: space.xs, paddingHorizontal: 9, paddingVertical: 3,
    borderRadius: 16, alignItems: 'center', borderWidth: 1 },
  actions: { flexDirection: 'row', flexWrap: 'wrap', justifyContent: 'flex-end', alignItems: 'center' },
  action: { minHeight: target, minWidth: target, alignItems: 'center', justifyContent: 'center' },
  retry: { flexDirection: 'row', gap: space.xs, paddingHorizontal: space.sm, borderRadius: 16 },
  emphasis: { fontWeight: '600', flexShrink: 1 },
})
