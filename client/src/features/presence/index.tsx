import { useEffect, useReducer, useSyncExternalStore } from 'react'
import type { Chat } from '../../api/chat'
import { AppText } from '../../ui/controls'
import { useChats } from '../chatContext'
import { groups } from '../groups/strings'
import { lastSeenLabel, onlineLabel } from './labels'

export function useOnline(chat: Chat) {
  const { presence } = useChats()
  return useSyncExternalStore(presence.subscribe, () => presence.get(chat) === 'online', () => false)
}

// Only visible text needs a timer. The chat list, composer and message history
// do not subscribe to the passage of time.
function useStatus(chat?: Chat) {
  const { presence } = useChats()
  const state = useSyncExternalStore(presence.subscribe, () => presence.get(chat), () => undefined)
  const [revision, tick] = useReducer(value => value + 1, 0)
  const now = performance.now()
  const away = typeof state === 'number' ? lastSeenLabel(now - state) : undefined
  const deadline = away && now + away.next
  useEffect(() => {
    if (deadline === undefined) return
    // A render can straddle a unit boundary. Use the deadline of the text
    // actually displayed so the first minute or hour is never skipped.
    const timer = setTimeout(tick, Math.max(1, Math.ceil(deadline - performance.now())))
    return () => clearTimeout(timer)
  }, [deadline, revision])
  if (state === 'online') return { full: onlineLabel, compact: onlineLabel, online: true }
  if (away) return { ...away, online: false }
}

export function useThreadSubtitle(chat?: Chat) {
  const status = useStatus(chat)
  const { typing } = useChats()
  const writing = useSyncExternalStore(typing.subscribe, () => typing.visible(chat), () => false)
  if (writing) return { full: 'Печатает…', compact: 'Печатает…', online: status?.online,
    hasStatus: true, typing: true }
  const fallback = chat?.kind === 'saved' ? 'Личные заметки и файлы' : chat?.kind === 'group' ? groups.people(chat.members_count) :
    chat?.peer ? '@' + chat.peer.username.replace(/^@/, '') : ''
  return { full: status?.full ?? fallback, compact: status?.compact ?? fallback,
    online: status?.online, hasStatus: !!status }
}

export function WebSubtitle({ chat, compact }: { chat: Chat; compact: boolean }) {
  const label = useThreadSubtitle(chat)
  // Keep the centered avatar and name still as the digit count and endings change.
  const width = label.online === false ? 192 : undefined
  return <AppText nativeID="thread-subtitle" testID="thread-subtitle" variant="caption"
    style={{ fontVariant: ['tabular-nums'], width, maxWidth: '100%' }} tone={label.typing || label.online ? 'accent' : 'secondary'}
    accessibilityLabel={label.full} numberOfLines={1}>
    {compact ? label.compact : label.full}
  </AppText>
}

export function InfoPresence({ chat }: { chat: Chat }) {
  const status = useStatus(chat)
  if (!status) return null
  return <AppText variant="callout" testID="info-presence" tone={status.online ? 'accent' : 'secondary'}
    style={{ fontVariant: ['tabular-nums'] }}>{status.full}</AppText>
}
