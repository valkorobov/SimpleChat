import { MessagesSquare } from 'lucide-react-native'
import { Platform } from 'react-native'
import { Chats } from '../../../../features/Chats'
import { useChats } from '../../../../features/chatContext'
import { Center } from '../../../../ui/controls'
import { ru } from '../../../../ui/strings'

export default function List() {
  const { wide, chats, system } = useChats()
  return wide ? <Center icon={MessagesSquare} symbol="bubble.left.and.bubble.right"
    text={chats.length || system ? ru.choose : ru.title} /> : Platform.OS === 'web' ? null : <Chats />
}
