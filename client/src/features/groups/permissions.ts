import type { Chat } from '../../api/chat'
import type { Member } from '../../api/groups'

export function permissions(role: Chat['role'], accountId: string, member: Member) {
  const other = accountId !== member.account_id && member.role !== 'owner'
  return {
    manage: other && role === 'owner',
    remove: other && (role === 'owner' || (role === 'admin' && member.role === 'member')),
  }
}
