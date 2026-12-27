import type { Chat, History } from '../api/chat'
import { identifier, sequence } from './validList.ts'

// Local pages can also contain confirmed receipts ahead of the applied cursor.
// The server snapshot itself cannot include versions beyond that boundary.
export function validHistory(page: History, chat: Pick<Chat, 'chat_id' | 'membership_id'>) {
  if (!identifier(page?.membership_id) || page.membership_id !== chat.membership_id || !sequence(page.snapshot_seq) ||
    !Array.isArray(page.items) || typeof page.has_more !== 'boolean' || (page.has_more && !page.items.length)) return false
  const ids = new Set<string>()
  let last = 0n
  for (const row of page.items) {
    if (!row || !identifier(row.message_id) || ids.has(row.message_id) || row.chat_id !== chat.chat_id ||
      !identifier(row.sender_id) || !['text', 'file', 'photo', 'video', 'sticker'].includes(row.kind) ||
      !Number.isFinite(Date.parse(row.created_at)) || !Number.isSafeInteger(row.content_version) ||
      !sequence(row.created_seq) || !sequence(row.updated_seq) || BigInt(row.created_seq) <= last ||
      BigInt(row.updated_seq) < BigInt(row.created_seq) || typeof row.text !== 'string' ||
      (row.forwarded_from && (typeof row.forwarded_from.author_display_name !== 'string' || !!row.deleted_at)) ||
      (row.reactions !== undefined && !Array.isArray(row.reactions)) ||
      (row.mentions !== undefined && !Array.isArray(row.mentions)) ||
      (row.reply_to && (!identifier(row.reply_to.message_id) || !sequence(row.reply_to.created_seq) ||
        !sequence(row.reply_to.updated_seq) || (!('deleted_at' in row.reply_to) && typeof row.reply_to.text !== 'string')))) return false
    ids.add(row.message_id)
    last = BigInt(row.created_seq)
  }
  return true
}

export function validSnapshot(page: History, chatId: string) {
  return validHistory(page, { chat_id: chatId, membership_id: page?.membership_id }) &&
    page.items.every(row => BigInt(row.updated_seq) <= BigInt(page.snapshot_seq) &&
      (!row.reply_to || BigInt(row.reply_to.updated_seq) <= BigInt(page.snapshot_seq)))
}
