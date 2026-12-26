import { Stack, useCanGoBack } from 'expo-router'
import { Pressable, View, useWindowDimensions } from 'react-native'
import { Avatar } from '../../ui/Avatar'
import { isIPad } from '../../platform/apple'
import { AppText } from '../../ui/controls'
import { target, space } from '../../ui/metrics'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { groups } from '../groups/strings'
import { useThreadSubtitle } from '../presence'
import { strings } from './strings'

export function PhoneTitle() {
  const { colors } = useTheme()
  const { chat, show, detailWidth } = useChats()
  const { fontScale } = useWindowDimensions()
  const subtitle = useThreadSubtitle(chat)
  if (!chat) return null
  const maxWidth = Math.max(target, detailWidth - 152)
  const available = Math.max(0, maxWidth - 36 - space.sm)
  const scale = Math.min(fontScale, 1.08)
  const compact = available / scale < 162
  // Reserve the widest caption while counting, including on iPhone SE.
  const width = subtitle.online === false ? Math.min(available, (compact ? 154 : 186) * scale) : undefined
  return <Pressable accessibilityRole="button" accessibilityLabel={chat.title + ', ' + subtitle.full}
    onPress={() => show('chatInfo')}
    style={({ pressed }) => ({ flexDirection: 'row', alignItems: 'center', gap: space.sm, cursor: isIPad ? 'pointer' : undefined,
      maxWidth, minHeight: target, borderRadius: space.md, backgroundColor: pressed ? colors.pressed : 'transparent' })}>
    <Avatar name={chat.title} size={36} chat={chat} />
    <View style={{ flexShrink: 1 }}>
      <AppText variant="headline" numberOfLines={1} maxFontSizeMultiplier={subtitle.hasStatus ? 1.12 : 1.5}>
        {chat.title}
      </AppText>
      {(fontScale <= 1.15 || subtitle.hasStatus) &&
        <AppText variant="caption" testID="thread-subtitle" tone={subtitle.online ? 'accent' : 'secondary'}
          numberOfLines={1} maxFontSizeMultiplier={1.08} adjustsFontSizeToFit minimumFontScale={0.85}
          style={{ fontVariant: ['tabular-nums'], width }}>{compact ? subtitle.compact : subtitle.full}</AppText>}
    </View>
  </Pressable>
}

export function PhoneToolbar({ back }: { back?: () => void }) {
  const canGoBack = useCanGoBack()
  const { show, wide, toggleSidebar, sidebarHidden } = useChats()
  const { colors } = useTheme()
  return <>
    {/* Direct links may not have a previous screen in the stack. */}
    {wide ? <Stack.Toolbar placement="left">
      <Stack.Toolbar.Button icon="sidebar.left" accessibilityLabel={sidebarHidden ? ru.showSidebar : ru.hideSidebar}
        tintColor={colors.accent} onPress={toggleSidebar} />
    </Stack.Toolbar> : !canGoBack && back && <Stack.Toolbar placement="left">
      <Stack.Toolbar.Button icon="chevron.backward" accessibilityLabel={strings.back}
        tintColor={colors.accent} onPress={back} />
    </Stack.Toolbar>}
    <Stack.Toolbar placement="right">
      <Stack.Toolbar.Button icon="info.circle" accessibilityLabel={groups.chatInfo}
        tintColor={colors.accent} onPress={() => show('chatInfo')} />
    </Stack.Toolbar>
  </>
}
