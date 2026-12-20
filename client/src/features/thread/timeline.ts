import type { Message } from '../../api/chat'
import type { Pending } from '../../sync/outbox'

export type Row = Message | Pending
export type Boundary = { count: number; read: string; last: string }

export const rowKey = (row: Row) => 'message_id' in row ? row.message_id : row.id
export const sentAt = (row: Row) => 'created_at' in row ? Date.parse(row.created_at) : row.createdAt
const author = (row: Row, accountId: string) => 'sender_id' in row ? row.sender_id : accountId
const separate = (row: Row) => 'status' in row ? row.status !== 'sending' : !!row.deleted_at

export function newDay(row: Row, previous?: Row) {
  return !previous || new Date(sentAt(row)).toDateString() !== new Date(sentAt(previous)).toDateString()
}

// Keep short runs from the same person together, but never span a divider or a retry.
export function joins(previous: Row | undefined, row: Row | undefined, accountId: string, divider: boolean) {
  if (!previous || !row || divider || separate(previous) || separate(row)) return false
  const gap = sentAt(row) - sentAt(previous)
  return gap >= 0 && gap <= 5 * 60_000 && author(row, accountId) === author(previous, accountId)
    && !newDay(row, previous)
}

export function timeline(messages: Message[], pending: Pending[], accountId: string): Row[] {
  if (!pending.length) return messages
  // A snapshot can arrive before the send promise settles or the outbox is reconciled.
  const waiting = new Map(pending.map(item => [item.id, item]))
  for (const message of messages) {
    if (message.sender_id === accountId && message.client_message_id) waiting.delete(message.client_message_id)
  }
  return [...messages, ...waiting.values()]
}

export function firstUnread(messages: Message[], boundary: Boundary, accountId: string) {
  let remaining = boundary.count
  if (!remaining) return -1
  // The opening boundary stays fixed even after a read receipt or a new message.
  const last = BigInt(boundary.last)
  const read = BigInt(boundary.read)
  for (let i = messages.length - 1; i >= 0; i--) {
    const message = messages[i]
    const seq = BigInt(message.created_seq)
    if (seq <= read) break
    if (message.sender_id === accountId || seq > last) continue
    if (message.deleted_at && BigInt(message.updated_seq) <= last) continue
    if (--remaining === 0) {
      // Deletion after opening leaves the divider in front of the next surviving unread.
      for (let j = i; j < messages.length && BigInt(messages[j].created_seq) <= last; j++) {
        if (!messages[j].deleted_at && messages[j].sender_id !== accountId) return j
      }
      break
    }
  }
  return -1
}
