import { MessagesSquare } from 'lucide-react-native'
import { Chats, useChats } from '../../features/Chats'
import { Center } from '../../ui/controls'
import { ru } from '../../ui/strings'

export default function List() {
  const { wide, chats, system } = useChats()
  return wide ? <Center icon={MessagesSquare} text={chats.length || system ? ru.choose : ru.title} /> : <Chats />
}
