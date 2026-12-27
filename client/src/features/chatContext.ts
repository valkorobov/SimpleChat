import { useRouter } from 'expo-router'
import { createContext, useCallback, useContext, type RefObject } from 'react'
import { Platform } from 'react-native'
import type { Chat } from '../api/chat'
import type { LocalAccess } from './offline/Local'
import type { Session } from '../api/transport'
import { conversationPath, type Conversation } from './conversationList'
import type { Anchor } from './thread/geometry'
import type { useChat } from '../sync/useChat'
import type { MenuAnchor } from '../ui/platformTypes'

export type MessageMode = 'forward' | 'edit' | 'delete'
export type MemberMode = 'transfer' | 'remove'
export type ChatPanel = 'write' | { lookup: string } | 'settings' | 'profile' | 'appearance' | 'storage'
  | { handle: string } | { profileId: string }
  | 'devices' | 'journal' | { eventId: number }
  | 'factors' | 'recovery' | 'emergency' | 'notifications' | 'serviceInvites'
  | { messageId: string; mode?: MessageMode; anchor?: MenuAnchor } | { attachmentId: string }
  | 'createGroup' | 'chatInfo' | 'invite' | 'editGroup' | 'incoming' | 'blocked'
  | { memberId: string; mode?: MemberMode } | null
export type ChatDialog = ChatPanel | { rowMembershipId: string; anchor?: MenuAnchor }
type ChatState = ReturnType<typeof useChat> & {
  dialog: ChatDialog; show: (dialog: ChatDialog) => void
  session: Session; wide: boolean; positions: Map<string, Anchor>
  leaveVoice: RefObject<((leave: () => void) => void) | null>
  focusOnOpen: RefObject<string | undefined>
  listWidth: number; detailWidth: number
  sidebarHidden: boolean; toggleSidebar: () => void
  onMenuVisible: (key: string, visible: boolean) => void; menu?: string
  leaving: Set<string>; accessLost: boolean; dismissNotice: () => void
}
export type PaneLayout = Pick<ChatState, 'wide' | 'detailWidth' | 'listWidth' | 'sidebarHidden' | 'toggleSidebar'>
export type LocalPanel = 'settings' | 'appearance' | 'storage' | null
type CachedPane = PaneLayout & {
  local: LocalAccess
  chat?: Chat
  chats: Chat[]
  system?: undefined
  show: (panel: LocalPanel) => void
  select: (item: Chat) => void
}

export const CachedPane = createContext<CachedPane | null>(null)

// Common UI can read layout and chat metadata. Only live screens get the
// authenticated context used by commands, presence and notifications.
export function useChatPane() {
  const cached = useContext(CachedPane)
  const live = useContext(ChatContext)
  if (cached) return cached
  if (live) return live
  throw new Error('Missing chat pane')
}

export const ChatContext = createContext<ChatState | null>(null)
export function useChats() {
  const value = useContext(ChatContext)
  if (!value) throw new Error('Missing ChatContext')
  return value
}

export function useSelectChat() {
  const router = useRouter()
  const pane = useChatPane()
  const { chat, wide } = pane
  const cachedSelect = 'local' in pane ? pane.select : undefined
  const { securitySelected, show, dismissNotice, focusOnOpen, leaveVoice } = 'local' in pane ? {} : pane
  const active = securitySelected ? 'security' : chat?.chat_id
  return useCallback((item: Conversation) => {
    if (cachedSelect) {
      if (item.kind !== 'system') cachedSelect(item)
      return
    }
    show?.(null)
    dismissNotice?.()
    const id = item.kind === 'system' ? 'security' : item.chat_id
    if (Platform.OS === 'web' && focusOnOpen) {
      // Capture keyboard intent before the narrow layout hides the selected row.
      const row = document.activeElement
      const keyboard = row?.id === 'chat-' + id && row.matches(':focus-visible')
      focusOnOpen.current = keyboard && active !== id ? id : undefined
      if (keyboard && active === id) document.getElementById('thread-title')?.focus({ preventScroll: true })
    }
    if (id === active) return
    const path = conversationPath(item)
    if (Platform.OS !== 'web' && wide && active) router.replace(path)
    else if (leaveVoice?.current) leaveVoice.current(() => router.push(path))
    else router.push(path)
  }, [cachedSelect, leaveVoice, show, dismissNotice, active, focusOnOpen, wide, router])
}
