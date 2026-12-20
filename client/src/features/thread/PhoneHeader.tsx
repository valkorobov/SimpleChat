import { Stack, useCanGoBack } from 'expo-router'
import { Pressable, Text, View, useWindowDimensions } from 'react-native'
import { Avatar } from '../../ui/Avatar'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { groups } from '../groups/strings'
import { strings } from './strings'

export function PhoneTitle() {
  const { chat, show } = useChats()
  const { colors } = useTheme()
  const { width, fontScale } = useWindowDimensions()
  if (!chat) return null
  const subtitle = chat.kind === 'group' ? groups.people(chat.members_count) : '@' + chat.peer?.username.replace(/^@/, '')
  return <Pressable accessibilityRole="button" accessibilityLabel={chat.title + ', ' + subtitle}
    onPress={() => show('chatInfo')}
    style={({ pressed }) => ({ flexDirection: 'row', alignItems: 'center', gap: 8,
      maxWidth: width - 152, minHeight: 44, opacity: pressed ? .65 : 1 })}>
    <Avatar name={chat.title} size={36} chat={chat} />
    <View style={{ flexShrink: 1 }}>
      <Text numberOfLines={1} dynamicTypeRamp="headline" maxFontSizeMultiplier={1.5}
        style={{ fontSize: 17, fontWeight: '600', color: colors.text }}>{chat.title}</Text>
      {fontScale <= 1.15 && <Text numberOfLines={1} dynamicTypeRamp="caption1"
        style={{ fontSize: 12, color: colors.secondary }}>{subtitle}</Text>}
    </View>
  </Pressable>
}

export function PhoneToolbar({ back }: { back: () => void }) {
  const canGoBack = useCanGoBack()
  const { show } = useChats()
  const { colors } = useTheme()
  return <>
    {/* Direct links may not have a previous screen in the stack. */}
    {!canGoBack && <Stack.Toolbar placement="left">
      <Stack.Toolbar.Button icon="chevron.backward" accessibilityLabel={strings.back}
        tintColor={colors.accent} onPress={back} />
    </Stack.Toolbar>}
    <Stack.Toolbar placement="right">
      <Stack.Toolbar.Button icon="info.circle" accessibilityLabel={groups.chatInfo}
        tintColor={colors.accent} onPress={() => show('chatInfo')} />
    </Stack.Toolbar>
  </>
}
