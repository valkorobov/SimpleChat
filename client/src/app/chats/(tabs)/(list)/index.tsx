import { useLocalSearchParams, useRouter } from 'expo-router'
import { MessagesSquare } from 'lucide-react-native'
import { useEffect } from 'react'
import { Platform } from 'react-native'
import { Chats } from '../../../../features/Chats'
import { useChatPane } from '../../../../features/chatContext'
import { Center } from '../../../../ui/controls'
import { ru } from '../../../../ui/strings'

export default function List() {
  const pane = useChatPane()
  const { wide, chats, system } = pane
  const { profile } = useLocalSearchParams()
  const router = useRouter()
  const show = 'local' in pane ? undefined : pane.show
  useEffect(() => {
    if (!show || typeof profile !== 'string' || !/^[a-z0-9_]{4,32}$/.test(profile)) return
    router.replace('/chats')
    show({ handle: profile })
  }, [profile, show, router])
  return wide ? <Center icon={MessagesSquare} symbol="bubble.left.and.bubble.right"
    text={chats.length || system ? ru.choose : ru.title} /> : Platform.OS === 'web' ? null : <Chats />
}
