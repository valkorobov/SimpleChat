import { Redirect, Slot, Stack } from 'expo-router'
import { isIOS, isIPhone } from '../../platform/apple'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { Connection } from '../offline/Connection'
import { useChatPane } from '../chatContext'

// Each tab owns its navigation bar. The conversation stack sits above all three.
export function TabStack({ tab }: { tab: 'chats' | 'settings' | 'searchTab' }) {
  const { colors, scheme } = useTheme()
  const pane = useChatPane()
  const { wide } = pane
  const connecting = 'local' in pane || pane.reconnecting
  if (!isIPhone && tab !== 'chats') return <Redirect href="/chats" />
  if (!isIOS) return <Slot />
  return <Stack screenOptions={{
    title: ru[tab],
    headerShown: !wide,
    headerTintColor: colors.text,
    headerRight: tab !== 'chats' && connecting ? () => <Connection /> : undefined,
    headerUserInterfaceStyle: scheme,
    headerTransparent: true,
    headerShadowVisible: false,
    headerLargeTitleEnabled: tab !== 'chats',
    headerLargeTitleShadowVisible: false,
    headerLargeTitleStyle: { color: colors.text },
    headerTitleStyle: { color: colors.text },
    contentStyle: { backgroundColor: colors.canvas },
  }} />
}
