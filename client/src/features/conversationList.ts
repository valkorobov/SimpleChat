import type { Chat } from '../api/chat'

export type Conversation = Chat | { kind: 'system' }

// Keep the API's order and the ordinary chat cache intact. At equal times the
// stable system key sorts ahead of the UUIDs in descending order.
export function withSecurity(chats: Chat[], latest?: string): Conversation[] {
  if (!latest) return chats
  const timestamp = Date.parse(latest)
  const index = chats.findIndex(item =>
    Date.parse(item.last_message?.created_at ?? item.created_at) <= timestamp)
  const rows: Conversation[] = chats.slice()
  rows.splice(index < 0 ? rows.length : index, 0, { kind: 'system' })
  return rows
}
