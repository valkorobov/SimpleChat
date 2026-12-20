import { useIsFocused, useLocalSearchParams, useRouter } from 'expo-router'
import { ActivityIndicator } from 'react-native'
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
  const back = () => router.canGoBack() ? router.back() : router.replace('/chats')
  if (id === 'security') return <SecurityThread />
  if (!chat) {
    return loadingChats ? <ActivityIndicator style={{ flex: 1 }} color={colors.accent} />
      : <Center text={chatsError ?? ru.noAccess} action={{ label: ru.back, onPress: back }} />
  }
  return <Thread key={chat.membership_id} {...thread} chat={chat} accountId={session.profile.account_id}
    active={focused && !dialog && !menu && id === chat.chat_id} positions={positions} onBack={wide ? undefined : back} />
}
