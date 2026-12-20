import type { Chat } from '../api/chat'

export type Conversation = Chat | { kind: 'system' }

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
