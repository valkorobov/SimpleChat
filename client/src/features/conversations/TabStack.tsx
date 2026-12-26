import { Redirect, Slot, Stack } from 'expo-router'
import { isIOS, isIPhone } from '../../platform/apple'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'

// Each tab owns its navigation bar. The conversation stack sits above all three.
export function TabStack({ tab }: { tab: 'chats' | 'settings' | 'searchTab' }) {
  const { colors, scheme } = useTheme()
  const { wide } = useChats()
  if (!isIPhone && tab !== 'chats') return <Redirect href="/chats" />
  if (!isIOS) return <Slot />
  return <Stack screenOptions={{
    title: ru[tab],
    headerShown: !wide,
    headerTintColor: colors.accent,
    headerUserInterfaceStyle: scheme,
    headerTransparent: true,
    headerShadowVisible: false,
    headerLargeTitleEnabled: true,
    headerLargeTitleShadowVisible: false,
    headerLargeTitleStyle: { color: colors.text },
    headerTitleStyle: { color: colors.text },
    contentStyle: { backgroundColor: tab === 'settings' ? colors.canvas : colors.surface },
  }} />
}
