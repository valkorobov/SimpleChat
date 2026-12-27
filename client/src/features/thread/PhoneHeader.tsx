import { Stack, useCanGoBack } from 'expo-router'
import { Pressable, View, useWindowDimensions } from 'react-native'
import { Avatar } from '../../ui/Avatar'
import { isIPad } from '../../platform/apple'
import { AppText } from '../../ui/controls'
import { target, space } from '../../ui/metrics'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import type { Chat } from '../../api/chat'
import { useChatPane, useChats } from '../chatContext'
import { useDial } from '../calls'
import { explainOffline } from '../offline/Connection'
import { local } from '../offline/content'
import { groups } from '../groups/strings'
import { useThreadSubtitle } from '../presence'
import { strings } from './strings'

export function PhoneTitle() {
  const pane = useChatPane()
  if (!pane.chat) return null
  if ('local' in pane || pane.thread.locked || pane.reconnecting) {
    const title = 'local' in pane || pane.reconnecting ? local.connecting : local.refreshing
    return <ThreadTitle chat={pane.chat} detailWidth={pane.detailWidth} readOnly={'local' in pane || pane.thread.locked}
      subtitle={{ full: title, compact: title, online: undefined, hasStatus: true }}
      onPress={'local' in pane ? () => explainOffline(pane.local) : pane.thread.locked
        ? pane.thread.onReload : () => pane.show('chatInfo')} />
  }
  return <LiveTitle chat={pane.chat} />
}

function LiveTitle({ chat }: { chat: Chat }) {
  const { show, detailWidth } = useChats()
  const subtitle = useThreadSubtitle(chat)
  return <ThreadTitle chat={chat} detailWidth={detailWidth} subtitle={subtitle} onPress={() => show('chatInfo')} />
}

function ThreadTitle({ chat, detailWidth, subtitle, onPress, readOnly }: {
  chat: Chat; detailWidth: number; subtitle: ReturnType<typeof useThreadSubtitle>; onPress: () => void; readOnly?: boolean
}) {
  const { colors } = useTheme()
  const { fontScale } = useWindowDimensions()
  const dial = useDial(readOnly ? undefined : chat)
  const maxWidth = Math.max(target, detailWidth - (dial?.video ? 262 : dial ? 218 : 152))
  const showAvatar = !dial || maxWidth >= 190
  const available = Math.max(0, maxWidth - (showAvatar ? 36 + space.sm : 0))
  const scale = Math.min(fontScale, 1.08)
  const compact = available / scale < 162
  // Reserve the widest caption while counting, including on iPhone SE.
  const width = subtitle.online === false ? Math.min(available, (compact ? 154 : 186) * scale) : undefined
  return <Pressable accessibilityRole="button" accessibilityLabel={chat.title + ', ' + subtitle.full}
    onPress={onPress}
    style={({ pressed }) => ({ flexDirection: 'row', alignItems: 'center', gap: space.sm, cursor: isIPad ? 'pointer' : undefined,
      maxWidth, minHeight: target, borderRadius: space.md, backgroundColor: pressed ? colors.pressed : 'transparent' })}>
    {showAvatar && <Avatar name={chat.title} size={36} chat={chat} local={readOnly} />}
    <View style={{ flexShrink: 1 }}>
      <AppText variant="headline" numberOfLines={1} maxFontSizeMultiplier={subtitle.hasStatus ? 1.12 : 1.5}>
        {chat.title}
      </AppText>
      {(fontScale <= 1.15 || subtitle.hasStatus) &&
        <AppText variant="caption" testID="thread-subtitle" tone={subtitle.typing || subtitle.online ? 'accent' : 'secondary'}
          numberOfLines={1} maxFontSizeMultiplier={1.08} adjustsFontSizeToFit minimumFontScale={0.85}
          style={{ fontVariant: ['tabular-nums'], width }}>{compact ? subtitle.compact : subtitle.full}</AppText>}
    </View>
  </Pressable>
}

export function PhoneToolbar({ back }: { back?: () => void }) {
  const canGoBack = useCanGoBack()
  const pane = useChatPane()
  const { wide, toggleSidebar, sidebarHidden } = pane
  const dial = useDial('local' in pane || pane.thread.locked || pane.reconnecting ? undefined : pane.chat)
  const info = 'local' in pane ? () => explainOffline(pane.local)
    : pane.thread.locked ? pane.thread.onReload : () => pane.show('chatInfo')
  const { colors } = useTheme()
  return <>
    {/* Direct links may not have a previous screen in the stack. */}
    {wide ? <Stack.Toolbar placement="left">
      <Stack.Toolbar.Button icon="sidebar.left" accessibilityLabel={sidebarHidden ? ru.showSidebar : ru.hideSidebar}
        tintColor={colors.text} onPress={toggleSidebar} />
    </Stack.Toolbar> : !canGoBack && back && <Stack.Toolbar placement="left">
      <Stack.Toolbar.Button icon="chevron.backward" accessibilityLabel={strings.back}
        tintColor={colors.text} onPress={back} />
    </Stack.Toolbar>}
    <Stack.Toolbar placement="right">
      {dial && <Stack.Toolbar.Button icon="phone" accessibilityLabel="Позвонить"
        tintColor={colors.text} onPress={dial.audio} />}
      {dial?.video && <Stack.Toolbar.Button icon="video" accessibilityLabel="Видеозвонок"
        tintColor={colors.text} onPress={dial.video} />}
      <Stack.Toolbar.Button icon="info.circle" accessibilityLabel={groups.chatInfo}
        tintColor={colors.text} onPress={info} />
    </Stack.Toolbar>
  </>
}
