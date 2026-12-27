import type { components } from './generated/schema'
import { api, ApiError } from './transport'

type Schema = components['schemas']
export type InviteAccess = Schema['InviteAccess']
export type InviteInfo = Schema['InviteInfo']
export type IssuedInvite = Schema['IssuedInvite']
export type InviteGrant = Schema['InviteGrant']
export type InviteAuditEntry = Schema['InviteAuditEntry']
export type InviteStatus = InviteInfo['status']

type Filter = Record<string, string | undefined>
export type InviteRead<T> = (signal: AbortSignal, cursor?: string) => Promise<T>
export type InviteWrite<T> = (signal: AbortSignal) => Promise<T>

export function serviceInvites(sessionId: string) {
  function list<T>(path: string, filter: Filter = {}): InviteRead<T> {
    return (signal, cursor) => {
      const params = new URLSearchParams()
      for (const [name, value] of Object.entries(filter)) if (value) params.set(name, value)
      if (cursor) params.set('cursor', cursor)
      params.set('limit', '20')
      return api.request<T>('/invites' + path + '?' + params.toString(), { sessionId, signal })
    }
  }

  const write = <T>(path: string, method: 'PUT' | 'POST', body?: unknown): InviteWrite<T> =>
    signal => api.request<T>('/invites' + path, { sessionId, signal, method, activity: true, body })

  return {
    async access(signal: AbortSignal) {
      try {
        return await api.request<InviteAccess>('/invites/access', { sessionId, signal })
      } catch (reason) {
        // Older servers only expose the original POST /invites endpoint.
        if (reason instanceof ApiError && [403, 404, 405].includes(reason.status)) return null
        throw reason
      }
    },
    history: (filter?: { status?: InviteStatus; issuer_id?: string; request_id?: string }) =>
      list<Schema['InvitePage_InviteInfo_']>('', filter),
    redemptions: (id: string) =>
      list<Schema['InvitePage_InviteRedemption_']>('/' + encodeURIComponent(id) + '/redemptions'),
    grants: (account_id?: string) => list<Schema['InvitePage_InviteGrant_']>('/grants', { account_id }),
    audit: (filter?: { action?: string; actor_id?: string; target_id?: string }) =>
      list<Schema['InvitePage_InviteAuditEntry_']>('/audit', filter),
    issue: (body: Schema['InviteRequest'] & { request_id: string }) => write<IssuedInvite>('', 'POST', body),
    revoke: (id: string) => write<InviteInfo>('/' + encodeURIComponent(id) + '/revoke', 'POST'),
    grant: (accountId: string, body: Schema['InviteGrantUpdate']) =>
      write<InviteGrant>('/grants/' + encodeURIComponent(accountId), 'PUT', body),
    policy: (body: Schema['InvitePolicyUpdate']) => write<InviteAccess>('/policy', 'PUT', body),
  }
}
