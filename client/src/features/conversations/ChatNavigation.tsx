import { Slot } from 'expo-router'
import { NativeTabs } from 'expo-router/native-tabs'
import { DynamicColorIOS } from 'react-native'
import { isIPhone } from '../../platform/apple'
import { paletteFor } from '../../ui/colors'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { useChatPane } from '../chatContext'
import { unreadBadge } from '../conversationList'

// Metro resolves the keyboard navigation and browser history helpers only on Web.
export function ChatNavigation(_props: { id?: string; wide: boolean }) { return null }
export function SkipToComposer() { return null }

export function ChatTabs() {
  const { highContrast } = useTheme()
  const { chats, system } = useChatPane()
  if (!isIPhone) return <Slot />

  const badge = unreadBadge(chats, system?.unread_count)
  const tint = DynamicColorIOS({
    light: paletteFor('light', highContrast).accent,
    dark: paletteFor('dark', highContrast).accent,
  })
  // UIKit draws white digits on the tab badge in both appearances.
  return <NativeTabs tintColor={tint} badgeBackgroundColor={paletteFor('light', highContrast).accent} disableTransparentOnScrollEdge>
    <NativeTabs.Trigger name="(list)" testID="tab-chats">
      <NativeTabs.Trigger.Icon sf={{ default: 'bubble.left.and.bubble.right', selected: 'bubble.left.and.bubble.right.fill' }} />
      <NativeTabs.Trigger.Label>{ru.chats}</NativeTabs.Trigger.Label>
      {badge && <NativeTabs.Trigger.Badge>{badge}</NativeTabs.Trigger.Badge>}
    </NativeTabs.Trigger>
    <NativeTabs.Trigger name="settings" testID="tab-settings">
      <NativeTabs.Trigger.Icon sf={{ default: 'gearshape', selected: 'gearshape.fill' }} />
      <NativeTabs.Trigger.Label>{ru.settings}</NativeTabs.Trigger.Label>
    </NativeTabs.Trigger>
    <NativeTabs.Trigger name="search" role="search" testID="tab-search" accessibilityLabel={ru.searchTab}>
      <NativeTabs.Trigger.Label>{ru.searchTab}</NativeTabs.Trigger.Label>
    </NativeTabs.Trigger>
  </NativeTabs>
}
