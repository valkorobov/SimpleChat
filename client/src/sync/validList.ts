import type { Chat, ChatList } from '../api/chat'

export const identifier = (value: unknown) => typeof value === 'string' && value.length > 0
export const sequence = (value: unknown) => typeof value === 'string' && /^(0|[1-9][0-9]{0,18})$/.test(value) &&
  BigInt(value) <= 9223372036854775807n
const timestamp = (value: unknown) => typeof value === 'string' && Number.isFinite(Date.parse(value))

function validPeer(peer: Chat['peer']) {
  return peer && identifier(peer.account_id) && typeof peer.display_name === 'string' && typeof peer.username === 'string'
}

function validReceipts(chat: Chat) {
  if (chat.read_receipts === undefined) return true
  if (!Array.isArray(chat.read_receipts)) return false
  // outgoingStatus uses binary search over disjoint spans.
  let end = 0n
  for (const span of chat.read_receipts) {
    if (!span || !sequence(span.after_seq) || !sequence(span.through_seq) ||
      BigInt(span.after_seq) < end || BigInt(span.after_seq) >= BigInt(span.through_seq)) return false
    end = BigInt(span.through_seq)
  }
  return end <= BigInt(chat.last_event_seq)
}

// Only a complete, unambiguous membership list can renew offline access.
export function validList(list: ChatList) {
  if (!Array.isArray(list?.items)) return false
  let saved = false
  const chats = new Set<string>()
  const memberships = new Set<string>()
  for (const chat of list.items) {
    if (!chat || !identifier(chat.chat_id) || !identifier(chat.membership_id) ||
      chats.has(chat.chat_id) || memberships.has(chat.membership_id) ||
      !['direct', 'group', 'saved'].includes(chat.kind) || typeof chat.hidden !== 'boolean' || typeof chat.archived !== 'boolean' ||
      typeof chat.blocked !== 'boolean' || typeof chat.blocked_by_me !== 'boolean' || typeof chat.muted !== 'boolean' ||
      !['owner', 'admin', 'member'].includes(chat.role) || !Number.isSafeInteger(chat.members_count) || chat.members_count < 0 ||
      !timestamp(chat.created_at) || (chat.pinned_at !== null && !timestamp(chat.pinned_at)) ||
      (chat.description !== null && typeof chat.description !== 'string') ||
      (chat.kind === 'direct' ? !validPeer(chat.peer) : chat.peer !== null) ||
      typeof chat.title !== 'string' || !sequence(chat.last_event_seq) || !sequence(chat.last_read_seq) ||
      !Number.isSafeInteger(chat.unread_count) || chat.unread_count < 0 ||
      BigInt(chat.last_read_seq) > BigInt(chat.last_event_seq) || !validReceipts(chat)) return false
    if (chat.kind === 'saved') {
      if (saved || chat.role !== 'member' || chat.members_count !== 1 || chat.avatar_id != null ||
        chat.hidden || chat.blocked || chat.blocked_by_me || chat.muted || chat.unread_count || chat.read_receipts?.length) return false
      saved = true
    }
    const last = chat.last_message
    if (last !== null && (!last || !identifier(last.message_id) || !identifier(last.sender_id) ||
      !timestamp(last.created_at) || (last.deleted_at != null && !timestamp(last.deleted_at)) ||
      (last.author != null && !validPeer(last.author)) || typeof last.text !== 'string' ||
      !sequence(last.created_seq) || BigInt(last.created_seq) > BigInt(chat.last_event_seq))) return false
    chats.add(chat.chat_id)
    memberships.add(chat.membership_id)
  }
  return true
}
