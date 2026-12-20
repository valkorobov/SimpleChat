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
import { strings } from './strings'

export function PhoneTitle() {
  const { chat, show, detailWidth } = useChats()
  const { fontScale } = useWindowDimensions()
  if (!chat) return null
  const subtitle = chat.kind === 'group' ? groups.people(chat.members_count) : '@' + chat.peer?.username.replace(/^@/, '')
  return <Pressable accessibilityRole="button" accessibilityLabel={chat.title + ', ' + subtitle}
    onPress={() => show('chatInfo')}
    style={({ pressed }) => ({ flexDirection: 'row', alignItems: 'center', gap: space.sm, cursor: isIPad ? 'pointer' : undefined,
      maxWidth: Math.max(target, detailWidth - 152), minHeight: target, opacity: pressed ? .65 : 1 })}>
    <Avatar name={chat.title} size={36} chat={chat} />
    <View style={{ flexShrink: 1 }}>
      <AppText variant="headline" numberOfLines={1} maxFontSizeMultiplier={1.5}>{chat.title}</AppText>
      {fontScale <= 1.15 && <AppText variant="caption" tone="secondary" numberOfLines={1}>{subtitle}</AppText>}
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
