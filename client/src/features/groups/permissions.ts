import type { Chat, Message } from '../../api/chat'
import type { Member } from '../../api/groups'

export function permissions(role: Chat['role'], accountId: string, member: Member) {
  const other = accountId !== member.account_id && member.role !== 'owner'
  return {
    manage: other && role === 'owner',
    remove: other && (role === 'owner' || (role === 'admin' && member.role === 'member')),
  }
}

// The list and the roster arrive separately. While they disagree, never combine
// the privileges of two roles. In particular a former owner cannot close a group.
export function currentRole(role: Chat['role'], accountId: string, members?: Member[]) {
  const actual = members?.find(item => item.account_id === accountId)?.role
  return actual === role ? actual : undefined
}

export function canModerate(chat: Chat, authorId: string, members?: Member[]) {
  if (chat.kind !== 'group') return false
  if (chat.role === 'owner') return true
  if (chat.role !== 'admin' || !members) return false
  // The server treats an author who has already left as an ordinary participant.
  const role = members.find(item => item.account_id === authorId)?.role
  return !role || role === 'member'
}

// Pending commands have no server message ID. The security feed is not a chat.
export function canReplyTo(message: Pick<Message, 'message_id' | 'deleted_at'> | undefined,
  blocked: boolean, enabled: boolean) {
  return enabled && !blocked && !!message?.message_id && !message.deleted_at
}

export function messageRights(row: Pick<Message, 'kind' | 'text' | 'deleted_at' | 'reactions' | 'attachment' | 'forwarded_from'>,
  mine: boolean, blocked: boolean, moderate: boolean) {
  const live = !row.deleted_at
  return {
    copy: live && !!row.text,
    edit: live && !row.forwarded_from && mine && !blocked && !row.attachment?.voice && row.kind !== 'sticker',
    remove: live && (mine || moderate),
    react: live && (!blocked || !!row.reactions?.some(value => value.mine)),
  }
}
