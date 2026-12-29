import { createContext, useContext } from 'react'
import type { Chat } from '../../api/chat'
import type { RoomConfig } from '../../api/groupCalls'
import type { RoomLink } from '../../platform/roomPath'

export type Entry = { create: true; chat?: Chat } | { id: string; link?: RoomLink } | { link: RoomLink }
export const GroupContext = createContext<{
  config?: RoomConfig
  busy: boolean
  sharing: boolean
  open: (entry: Entry) => void
  refresh: number
} | null>(null)

export function useRoomLauncher(chat?: Chat) {
  const rooms = useContext(GroupContext)
  if (!rooms?.config?.enabled || rooms.busy || (chat && (chat.kind !== 'group' || chat.role === 'member'))) return
  return () => rooms.open({ create: true, chat })
}
