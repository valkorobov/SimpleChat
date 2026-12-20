import type { Chat } from './chat'
import type { components } from './generated/schema'
import { api } from './transport'

type Schema = components['schemas']
export type Member = Schema['MemberResponse']
type GroupFields = Schema['GroupBody']
type Preferences = Schema['Preferences']

export function createGroup(sessionId: string, body: GroupFields) {
  return api.request<Chat>('/chats/group', { method: 'POST', sessionId, body, activity: true })
}

export function incomingInvites(sessionId: string, signal: AbortSignal) {
  return api.request<Schema['InvitesResponse']>('/group-invites', { sessionId, signal })
}

export function acceptInvite(sessionId: string, inviteId: string) {
  return api.request<Chat>(`/group-invites/${inviteId}/accept`, { method: 'POST', sessionId, activity: true })
}

export function declineInvite(sessionId: string, inviteId: string) {
  return api.request<void>(`/group-invites/${inviteId}/decline`, { method: 'POST', sessionId, activity: true })
}

export function blockedPeople(sessionId: string, signal: AbortSignal) {
  return api.request<Schema['BlocksResponse']>('/blocks', { sessionId, signal })
}

export function setBlocked(sessionId: string, accountId: string, blocked: boolean) {
  return api.request<void>(`/blocks/${accountId}`, {
    sessionId, method: blocked ? 'PUT' : 'DELETE', activity: true,
  })
}

// Keep every request tied to the membership that was visible when the user acted.
export function chatCommands(sessionId: string, chat: Chat) {
  const path = '/chats/' + chat.chat_id
  const headers = { 'X-Membership-Id': chat.membership_id }
  const change = <T = void>(method: 'POST' | 'DELETE' | 'PATCH', suffix: string, body?: unknown) =>
    api.request<T>(path + suffix, { method, sessionId, headers, body, activity: true })
  return {
    members: (signal: AbortSignal) => api.request<Schema['MembersResponse']>(
      path + '/members', { sessionId, headers, signal }),
    edit: (fields: GroupFields) => change('PATCH', '', fields),
    preferences: (prefs: Preferences) => change('PATCH', '/preferences', prefs),
    invite: (account_id: string) => change<Schema['InviteView']>('POST', '/invites', { account_id }),
    revoke: (id: string) => change('DELETE', '/invites/' + id),
    changeRole: (id: string, role: 'admin' | 'member') => change('PATCH', '/members/' + id, { role }),
    transfer: (account_id: string) => change('POST', '/transfer-ownership', { account_id }),
    remove: (id: string) => change('DELETE', '/members/' + id),
    leave: () => change('POST', '/leave'),
    close: () => change('POST', '/close'),
  }
}
