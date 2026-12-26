import { useIsFocused, useLocalSearchParams, useRouter } from 'expo-router'
import { ActivityIndicator, Platform } from 'react-native'
import { useChats } from '../../features/chatContext'
import { SecurityThread } from '../../features/security'
import { Thread } from '../../features/thread'
import { Center } from '../../ui/controls'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'

export default function Detail() {
  const { colors } = useTheme()
  const router = useRouter()
  const focused = useIsFocused()
  const { id } = useLocalSearchParams<{ id: string }>()
  const { wide, chat, session, dialog, menu, positions, thread, loadingChats, chatsError } = useChats()
  const back = () => {
    // Narrowing the browser after visiting several threads still needs a
    // one-step path to the list. Browser Back keeps its normal history.
    if (Platform.OS === 'web') return router.dismissTo('/chats')
    if (router.canGoBack()) router.back()
    else router.replace('/chats')
  }
  // The browser keeps earlier routes for Back/Forward. Only the current route
  // should own the composer, its paste listener and its pending upload.
  if (Platform.OS === 'web' && !focused) return null
  if (id === 'security') return <SecurityThread back={back} />
  if (!chat) {
    return loadingChats ? <ActivityIndicator style={{ flex: 1 }} color={colors.accent} accessibilityLabel={ru.loadingChats} />
      : <Center text={chatsError ?? ru.noAccess} action={{ label: ru.back, onPress: back }} />
  }
  return <Thread key={chat.membership_id} {...thread} chat={chat} accountId={session.profile.account_id}
    active={focused && !dialog && !menu && id === chat.chat_id} positions={positions} onBack={wide ? undefined : back} />
}
