import type { Chat } from '../api/chat'
import { ru } from '../ui/strings.ts'
import { groups } from './groups/strings.ts'
import { security } from './security/strings.ts'
import { strings } from './thread/strings.ts'

export type Conversation = Chat | { kind: 'system' }

export function conversationPath(item: Conversation) {
  return '/chats/' + (item.kind === 'system' ? 'security' : item.chat_id)
}

// Archive and muted conversations still show unread counts in the chat list.
export function unreadBadge(chats: Chat[], securityUnread = 0) {
  const count = chats.reduce((sum, chat) => chat.hidden ? sum : sum + chat.unread_count, securityUnread)
  return count > 99 ? '99+' : count > 0 ? String(count) : undefined
}

// A rejoined group has a new membership and must not inherit the previous menu.
export function chatForActions(chats: Chat[], membershipId: string) {
  return chats.find(chat => chat.membership_id === membershipId && !chat.hidden)
}

export function pinSwipe(dx: number, dy: number) {
  if (Math.max(Math.abs(dx), Math.abs(dy)) < 10) return 'pending'
  if (dx >= 0 || -dx < Math.abs(dy) * 1.6) return 'cancel'
  return dx <= -76 ? 'commit' : 'drag'
}

export function canPin(chat: Conversation) {
  return chat.kind !== 'system' && !chat.archived && !chat.hidden
}

// Keep the API's order and the ordinary chat cache intact. At equal times the
// stable system key sorts ahead of the UUIDs in descending order.
export function withSecurity(all: Chat[], latest?: string, archive = false): Conversation[] {
  const chats = all.filter(item => !item.hidden && item.archived === archive)
  if (archive || !latest) return chats.length === all.length ? all : chats
  const timestamp = Date.parse(latest)
  const index = chats.findIndex(item => !item.pinned_at &&
    Date.parse(item.last_message?.created_at ?? item.created_at) <= timestamp)
  const rows: Conversation[] = chats
  rows.splice(index < 0 ? rows.length : index, 0, { kind: 'system' })
  return rows
}

// These are the same membership-scoped commands in the menu, VoiceOver and chat details.
export function chatShortcuts(chat: Chat) {
  if (chat.hidden) return []
  const pin = { name: 'pin', label: chat.pinned_at ? groups.unpin : groups.pin,
    symbol: chat.pinned_at ? 'pin.slash' : 'pin', fields: { pinned: !chat.pinned_at } } as const
  const mute = { name: 'mute', label: chat.muted ? groups.unmute : groups.mute,
    symbol: chat.muted ? 'bell' : 'bell.slash', fields: { muted: !chat.muted } } as const
  const archive = { name: 'archive', label: chat.archived ? groups.restore : groups.toArchive,
    symbol: chat.archived ? 'tray.and.arrow.up' : 'archivebox', fields: { archived: !chat.archived } } as const
  if (chat.kind === 'saved') return canPin(chat) ? [pin, archive] : [archive]
  return canPin(chat) ? [pin, mute, archive] : [mute, archive]
}

export function previewFor(chat: Chat, accountId: string) {
  const last = chat.last_message
  if (!last) return { text: ru.noMessages }
  if (last.deleted_at) return { text: strings.deleted }
  const author = chat.kind === 'saved' ? undefined : last.sender_id === accountId ? ru.you
    : chat.kind === 'group' ? last.author?.display_name || groups.member : undefined
  return { author, text: last.text.replace(/\s+/g, ' ').trim() }
}

// The local snapshot supplies the same conversation rows, without a
// security preview. Only the dedicated Search tab includes archived matches.
export function visibleConversations(chats: Chat[], latest: string | undefined, query: string,
  archive: boolean, searchTab: boolean) {
  return searchTab ? searchTabResults(chats, latest, query) : searchChats(withSecurity(chats, latest, archive), query)
}

// The phone's Search tab also finds archived chats, after the main results.
// Keep them out of the suggestions until the user actually enters a query.
export function searchTabResults(chats: Chat[], latest: string | undefined, query: string) {
  const main = withSecurity(chats, latest)
  if (!query.trim()) return main
  return searchChats([...main, ...withSecurity(chats, undefined, true)], query)
}

// A match never opens the thread or requests message history.
export function searchChats(rows: Conversation[], query: string) {
  const normalize = (text: string) => text.trim().toLowerCase().replace(/ё/g, 'е')
  const needle = normalize(query)
  if (!needle) return rows
  return rows.filter(item => {
    if (item.kind === 'system') return normalize(security.title).includes(needle)
    return normalize(item.title).includes(needle) ||
      (item.peer && normalize('@' + item.peer.username).includes(needle))
  })
}
