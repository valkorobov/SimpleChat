import type { Chat } from '../api/chat'

export type Conversation = Chat | { kind: 'system' }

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
