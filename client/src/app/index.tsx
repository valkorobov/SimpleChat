import { Redirect } from 'expo-router'
import { useContext } from 'react'
import { Live } from '../features/offline/Live'

export default function Index() {
  const selected = useContext(Live)?.selected
  return <Redirect href={selected ? '/chats/' + selected.chat_id : '/chats'} />
}
