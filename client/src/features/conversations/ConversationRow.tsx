import { BellOff, Pin } from 'lucide-react-native'
import { memo, type ReactNode } from 'react'
import { Platform, Pressable, StyleSheet, View, useWindowDimensions } from 'react-native'
import type { Chat } from '../../api/chat'
import type { SecurityEvent } from '../../api/security'
import { isIOS, isIPad } from '../../platform/apple'
import { outgoingStatus, type OutgoingStatus } from '../../sync/read'
import { Avatar } from '../../ui/Avatar'
import { AppText } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { localTime, ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { ChatRowButton } from '../ChatRowButton'
import { ReadMark } from '../ReadMark'
import { useChats } from '../chatContext'
import { previewFor, type Conversation } from '../conversationList'
import { groups } from '../groups/strings'
import { useOnline } from '../presence'
import { onlineLabel } from '../presence/labels'
import { Shield } from '../security/Shield'
import { security, titleFor } from '../security/strings'
import { strings } from '../thread/strings'

type Selection = { selected: boolean; select: (chat: Conversation) => void }
type Size = { wide: boolean; listWidth: number }
type ChatRow = { item: Chat; accountId: string; selected: boolean; select: (item: Chat) => void }
type Row = {
  title: string; selected: boolean; author?: string; text: string; time?: string; receipt?: OutgoingStatus
  pinned?: boolean; muted?: boolean; unread: number
}
const web = Platform.OS === 'web'
const avatarSize = isIPad || web ? 44 : 52

export const ConversationRow = memo(function ConversationRow(props: ChatRow) {
  const { wide, listWidth } = useChats()
  const online = useOnline(props.item)
  return <ChatPreview {...props} wide={wide} listWidth={listWidth} online={online} />
})

// Local rows never subscribe to presence or mount the live menu, swipe actions
// or image loader, even if a session has already been restored in parallel.
export function SavedConversationRow(props: Size & ChatRow) {
  return <ChatPreview {...props} online={false} local />
}

function ChatPreview({ item, accountId, selected, select, wide, listWidth, online, local }: Size & ChatRow & {
  online: boolean; local?: boolean
}) {
  const { author, text } = previewFor(item, accountId)
  const { colors } = useTheme()
  const receipt = outgoingStatus(item, item.last_message, accountId)
  const time = item.last_message ? localTime(item.last_message.created_at) : undefined
  const label = [item.title, online && onlineLabel, item.kind === 'group' && groups.people(item.members_count),
    item.pinned_at && groups.pinned, item.muted && groups.muted, item.unread_count > 0 && ru.unread(item.unread_count),
    time, author, text, receipt && strings[receipt]].filter(Boolean).join(', ')
  const content = <RowContent wide={wide} listWidth={listWidth} title={item.title}
      selected={selected} author={author} text={text} time={time} receipt={receipt}
      pinned={!!item.pinned_at} muted={item.muted} unread={item.unread_count}>
      <View>
        <Avatar name={item.title} size={avatarSize} chat={local ? undefined : item} />
        {online && <View aria-hidden pointerEvents="none" testID={'online-' + item.chat_id}
          style={[styles.online, { backgroundColor: colors.accent,
            borderColor: selected ? colors.selected : colors.canvas }]} />}
      </View>
    </RowContent>
  if (!local) return <ChatRowButton item={item} selected={selected} select={select} label={label}>
    {content}
  </ChatRowButton>
  return <Pressable onPress={() => select(item)} accessibilityRole="button"
    accessibilityLabel={label} accessibilityState={{ selected }} testID={'offline-chat-' + item.chat_id}
    style={({ pressed }) => [wide && styles.inset,
      { backgroundColor: pressed ? colors.pressed : selected ? colors.selected : colors.canvas }]}>
    {content}
  </Pressable>
}

// Security has its own read cursor and cannot be pinned, archived or muted.
export function SecurityRow({ latest, unread, selected, select }: Selection & {
  latest: Pick<SecurityEvent, 'kind' | 'count' | 'created_at'>; unread: number
}) {
  const { colors } = useTheme()
  const { wide, listWidth } = useChats()
  const text = titleFor(latest)
  const time = localTime(latest.created_at)
  const label = [security.title, security.readOnly, unread > 0 && ru.unread(unread), time, text].filter(Boolean).join(', ')
  return <Pressable onPress={() => select({ kind: 'system' })} accessibilityRole="button"
    accessibilityLabel={label} accessibilityState={{ selected }} testID="security-row"
    nativeID={web ? 'chat-security' : undefined} aria-current={web && selected ? 'page' : undefined}
    style={({ pressed }) => [(!isIOS || wide) && styles.inset, isIPad && { cursor: 'pointer' },
      { backgroundColor: pressed ? colors.pressed : selected ? colors.selected : colors.canvas }]}>
    <RowContent wide={wide} listWidth={listWidth} title={security.title} selected={selected} time={time} text={text} unread={unread}>
      <Shield size={avatarSize} />
    </RowContent>
  </Pressable>
}

function RowContent({ title, selected, author, text, time, receipt, pinned, muted, unread, children,
  wide, listWidth }: Row & Size & { children: ReactNode }) {
  const { colors, highContrast } = useTheme()
  const { fontScale } = useWindowDimensions()
  const sidebar = isIOS && wide
  const expanded = isIOS && (fontScale > 1.25 || listWidth / fontScale < (sidebar ? 300 : 325))
  const statusSize = expanded ? Math.min(24, Math.round(14 * fontScale)) : 14
  // Match the badge height so clearing unread counts above a chat doesn't shift it on return.
  const date = time && <View style={styles.date}>
    {receipt && <ReadMark status={receipt} />}
    <AppText variant="caption" tone={unread && !muted ? 'accent' : 'secondary'}
      style={[styles.tabular, expanded && styles.statusHeight]}>{time}</AppText>
  </View>
  const quiet = muted && <SymbolIcon icon={BellOff} symbol="bell.slash.fill" size={statusSize} color={colors.secondary} />
  const pin = pinned && <SymbolIcon icon={Pin} symbol="pin.fill" size={statusSize} color={colors.secondary} />
  const count = unread > 0 && <View style={[styles.badge, styles.statusHeight,
    { backgroundColor: muted ? colors.reaction : colors.accent }]}>
    <AppText variant="caption" tone={muted ? 'secondary' : 'onAccent'} accessibilityLabel={ru.unread(unread)}
      style={[styles.tabular, { fontWeight: '600' }]}>{unread > 99 ? '99+' : unread}</AppText>
  </View>
  return <View style={[styles.row, (sidebar || web) && styles.sidebar, expanded && { alignItems: 'flex-start' }]}>
    {children}
    <View style={styles.content}>
      <View style={styles.line}>
        <AppText numberOfLines={expanded ? 2 : 1} variant="headline"
          style={[styles.grow, wide && { fontWeight: selected ? '700' : '500' }]}>{title}</AppText>
        {!expanded && quiet}
        {!expanded && date}
      </View>
      <View style={styles.line}>
        <View style={[styles.grow, styles.preview, expanded && { flexDirection: 'column' }]}>
          {!!author && <AppText numberOfLines={1} variant="callout" tone="secondary"
            style={[styles.author, !expanded && { maxWidth: '45%' }]}>{author}:</AppText>}
          <AppText numberOfLines={expanded ? 2 : 1} variant="callout" tone="secondary"
            style={!expanded && styles.grow}>{text}</AppText>
        </View>
        {!expanded && pin}
        {!expanded && count}
      </View>
      {expanded && (time || muted || pinned || unread > 0) && <View style={[styles.line, { flexWrap: 'wrap' }]}>
        {date}<View style={styles.grow} />{quiet}{pin}{count}
      </View>}
    </View>
    {isIOS && !wide && <View style={[styles.rule, { backgroundColor: colors.divider,
      height: highContrast ? 1 : StyleSheet.hairlineWidth }]} />}
  </View>
}

const styles = StyleSheet.create({
  online: { position: 'absolute', right: 0, bottom: 0, width: 14, height: 14, borderRadius: 7, borderWidth: 2 },
  inset: { marginHorizontal: space.sm, borderRadius: 16 },
  sidebar: { paddingHorizontal: space.sm, paddingVertical: 10, gap: space.sm },
  row: { flexDirection: 'row', alignItems: 'center', gap: space.md,
    paddingHorizontal: isIOS ? space.lg : space.md, paddingVertical: space.md },
  content: { flex: 1, minWidth: 0, gap: space.xs },
  rule: { position: 'absolute', bottom: 0, right: 0, left: space.lg + avatarSize + space.md },
  line: { flexDirection: 'row', alignItems: 'center', gap: 6 },
  date: { flexDirection: 'row', alignItems: 'center', gap: space.xs },
  tabular: { fontVariant: ['tabular-nums'] },
  grow: { flex: 1, minWidth: 0 },
  preview: { flexDirection: 'row', columnGap: space.xs },
  author: { fontWeight: '500' },
  statusHeight: { minHeight: 22, paddingVertical: 2 },
  badge: { minWidth: 22, borderRadius: 50, paddingHorizontal: 6,
    alignItems: 'center', justifyContent: 'center' },
})
