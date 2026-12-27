import { useIsFocused, useLocalSearchParams, useRouter } from 'expo-router'
import { useContext, useLayoutEffect } from 'react'
import { Platform } from 'react-native'
import { CachedPane, useChats } from '../../features/chatContext'
import { SavedThread, WaitingHistory } from '../../features/offline/Reader'
import { SecurityThread } from '../../features/security'
import { Thread } from '../../features/thread'
import { Center, Loading } from '../../ui/controls'
import { ru } from '../../ui/strings'

export default function Detail() {
  const router = useRouter()
  const { id } = useLocalSearchParams<{ id: string }>()
  const back = () => {
    // Narrowing the browser after visiting several threads still needs a
    // one-step path to the list. Browser Back keeps its normal history.
    if (Platform.OS === 'web') return router.dismissTo('/chats')
    if (router.canGoBack()) router.back()
    else router.replace('/chats')
  }
  const cached = useContext(CachedPane)
  return cached ? <SavedThread id={id} back={back} /> : <LiveDetail id={id} back={back} />
}

function LiveDetail({ id, back }: { id: string; back: () => void }) {
  const focused = useIsFocused()
  const { wide, chat, session, dialog, menu, positions, thread, loadingChats, chatsError, focusOnOpen } = useChats()
  // The route may arrive before the list data. Wait until its own title has mounted.
  useLayoutEffect(() => {
    if (Platform.OS !== 'web' || !focused || focusOnOpen.current !== id) return
    if (id !== 'security' && chat?.chat_id !== id) return
    focusOnOpen.current = undefined
    document.getElementById('thread-title')?.focus({ preventScroll: true })
  }, [focused, id, chat?.chat_id, focusOnOpen])
  // The browser keeps earlier routes for Back/Forward. Only the current route
  // should own the composer, its paste listener and its pending upload.
  if (Platform.OS === 'web' && !focused) return null
  if (id === 'security') return <SecurityThread back={back} />
  if (!chat) {
    return loadingChats ? <Loading text={ru.loadingChats} fill />
      : <Center text={chatsError ?? ru.noAccess} action={{ label: ru.back, onPress: back }} />
  }
  if (thread.locked) {
    if (thread.preview) return <WaitingHistory key={chat.membership_id} chat={chat} positions={positions}
      accountId={session.profile.account_id} history={thread.preview.history} back={back} />
    return thread.error
      ? <Center text={thread.error} action={{ label: ru.tryAgain, onPress: thread.onReload }} />
      : <Loading text="Обновляем сообщения" fill />
  }
  return <Thread key={chat.membership_id} {...thread} chat={chat} accountId={session.profile.account_id}
    active={focused && !dialog && !menu && id === chat.chat_id} positions={positions} onBack={wide ? undefined : back} />
}
