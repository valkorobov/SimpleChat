import { Bookmark } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { ListRow, Notice } from '../../ui/controls'
import { useChats, useSelectChat } from '../chatContext'

export function SavedEntry({ disabled }: { disabled?: boolean }) {
  const { chats, savedEnabled, getSaved, online } = useChats()
  const select = useSelectChat()
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  if (!savedEnabled) return null
  async function open() {
    setFailed(false)
    setBusy(true)
    try {
      const chat = await getSaved()
      if (mounted.current) select(chat)
    } catch {
      if (mounted.current) setFailed(true)
    } finally {
      if (mounted.current) setBusy(false)
    }
  }
  return <>
    <ListRow label="Избранное" icon={Bookmark} symbol="bookmark.fill" disclosure busy={busy}
      disabled={disabled || busy || (!online && !chats.some(chat => chat.kind === 'saved'))} onPress={open} />
    {failed && <Notice text="Не удалось открыть Избранное. Попробуйте ещё раз." />}
  </>
}
