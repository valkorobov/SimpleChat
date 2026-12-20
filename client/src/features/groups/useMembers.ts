import { useQuery } from '@tanstack/react-query'
import type { Chat } from '../../api/chat'
import { chatCommands } from '../../api/groups'
import { useChats } from '../chatContext'
import { currentRole } from './permissions'

export function useMembers(chat: Chat, enabled = true) {
  const { session } = useChats()
  const query = useQuery({
    queryKey: ['groups', session.session_id, chat.membership_id],
    queryFn: ({ signal }) => chatCommands(session.session_id, chat).members(signal),
    enabled: enabled && chat.kind === 'group', networkMode: 'always', retry: false, gcTime: 0,
  })
  const data = enabled && !query.isError ? query.data : undefined
  return { data, role: currentRole(chat.role, session.profile.account_id, data?.items),
    pending: query.isPending, retry: query.refetch }
}
