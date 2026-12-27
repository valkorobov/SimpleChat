import { useRouter } from 'expo-router'
import { createContext, useCallback, useContext, type RefObject } from 'react'
import { Platform } from 'react-native'
import type { Session } from '../api/transport'
import { conversationPath, type Conversation } from './conversationList'
import type { Anchor } from './thread/geometry'
import type { useChat } from '../sync/useChat'
import type { MenuAnchor } from '../ui/platformTypes'

export type MessageMode = 'edit' | 'delete'
export type MemberMode = 'transfer' | 'remove'
export type ChatPanel = 'write' | { lookup: string } | 'settings' | 'profile' | 'appearance' | 'storage'
  | 'devices' | 'journal' | { eventId: number }
  | 'factors' | 'recovery' | 'emergency' | 'notifications'
  | { messageId: string; mode?: MessageMode; anchor?: MenuAnchor } | { attachmentId: string }
  | 'createGroup' | 'chatInfo' | 'invite' | 'editGroup' | 'incoming' | 'blocked'
  | { memberId: string; mode?: MemberMode } | null
export type ChatDialog = ChatPanel | { rowMembershipId: string; anchor?: MenuAnchor }
type ChatState = ReturnType<typeof useChat> & {
  dialog: ChatDialog; show: (dialog: ChatDialog) => void
  session: Session; wide: boolean; positions: Map<string, Anchor>
  focusOnOpen: RefObject<string | undefined>
  listWidth: number; detailWidth: number
  sidebarHidden: boolean; toggleSidebar: () => void
  onMenuVisible: (key: string, visible: boolean) => void; menu?: string
  leaving: Set<string>; accessLost: boolean; dismissNotice: () => void
}
export const ChatContext = createContext<ChatState | null>(null)
export function useChats() {
  const value = useContext(ChatContext)
  if (!value) throw new Error('Missing ChatContext')
  return value
}

export function useSelectChat() {
  const router = useRouter()
  const { chat, securitySelected, wide, show, dismissNotice, focusOnOpen } = useChats()
  const active = securitySelected ? 'security' : chat?.chat_id
  return useCallback((item: Conversation) => {
    show(null)
    dismissNotice()
    const id = item.kind === 'system' ? 'security' : item.chat_id
    if (Platform.OS === 'web') {
      // Capture keyboard intent before the narrow layout hides the selected row.
      const row = document.activeElement
      const keyboard = row?.id === 'chat-' + id && row.matches(':focus-visible')
      focusOnOpen.current = keyboard && active !== id ? id : undefined
      if (keyboard && active === id) document.getElementById('thread-title')?.focus({ preventScroll: true })
    }
    if (id === active) return
    const path = conversationPath(item)
    if (Platform.OS !== 'web' && wide && active) router.replace(path)
    else router.push(path)
  }, [show, dismissNotice, active, focusOnOpen, wide, router])
}
