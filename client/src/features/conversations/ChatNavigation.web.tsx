import { useEffect, useLayoutEffect, useRef } from 'react'
import { ru } from '../../ui/strings'
import { useChats } from '../chatContext'

// Keep the sidebar and browser history in the parent stack.
export { Slot as ChatTabs } from 'expo-router'

export function ChatNavigation({ id, wide }: { id?: string; wide: boolean }) {
  const { show, dialog } = useChats()
  const previous = useRef(id)
  useLayoutEffect(() => {
    const last = previous.current
    previous.current = id
    if (last && !id) {
      const row = document.getElementById('chat-' + last)
      const target = row ?? document.getElementById('chat-search')
      target?.focus({ preventScroll: true })
      row?.scrollIntoView({ block: 'nearest' })
    } else if (id && last !== id && document.activeElement?.id === 'chat-' + id &&
      document.activeElement.matches(':focus-visible')) {
      document.getElementById('thread-title')?.focus({ preventScroll: true })
    }
  }, [id])
  useEffect(() => {
    if (!dialog) return
    const dismiss = () => show(null)
    window.addEventListener('popstate', dismiss)
    return () => window.removeEventListener('popstate', dismiss)
  }, [dialog, show])

  if (!id || !wide) return null
  // Like Pressable, use an explicit tabIndex for WebKit's default Tab order.
  return <button className="sc-skip" tabIndex={0} onClick={() => document.getElementById('thread-title')?.focus()}>
    {ru.toThread}
  </button>
}

// Keep this after the title in tab order. On narrow screens the browser
// resumes tabbing just after the now hidden sidebar, even if focus is on body.
export function SkipToComposer() {
  return <button className="sc-skip" tabIndex={0} onClick={() => document.getElementById('message-input')?.focus()}>
    {ru.toComposer}
  </button>
}
