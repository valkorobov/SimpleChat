import { createContext, useContext } from 'react'
import type { Session } from '../api/transport'
import type { useChat } from '../sync/useChat'

export type ChatPanel = 'write' | 'settings' | 'devices' | 'journal' | { eventId: number }
  | 'factors' | 'recovery' | 'emergency' | 'notifications'
  | { messageId: string } | { attachmentId: string }
  | 'createGroup' | 'chatInfo' | 'invite' | 'editGroup' | 'incoming' | 'blocked' | { memberId: string } | null
export type ChatDialog = ChatPanel | { rowMembershipId: string }
type ChatState = ReturnType<typeof useChat> & {
  dialog: ChatDialog; show: (dialog: ChatDialog) => void
  session: Session; wide: boolean; positions: Map<string, number>
  leaving: Set<string>; accessLost: boolean; dismissNotice: () => void
}
export const ChatContext = createContext<ChatState | null>(null)
export function useChats() {
  const value = useContext(ChatContext)
  if (!value) throw new Error('Missing ChatContext')
  return value
}
