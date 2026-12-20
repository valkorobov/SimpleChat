import { getKey } from '../platform/passkeys'
import type { components } from './generated/schema'
import type { Options, Proof } from './factors'
import { api, type LoginApproval } from './transport'

export type Approval = components['schemas']['Approval'] & { region?: string | null }
export type Review = components['schemas']['Review']
type Overview = components['schemas']['Queue']
const route = (id: string, action: string) => '/approvals/' + encodeURIComponent(id) + '/' + action

export function listApprovals(sessionId: string, signal?: AbortSignal) {
  return api.request<Overview>('/approvals', { sessionId, signal })
}

export function getReview(sessionId: string, signal?: AbortSignal) {
  return api.request<Review | null>('/approvals/review', { sessionId, signal })
}

export function updateReview(sessionId: string, body: components['schemas']['ReviewUpdate']) {
  return api.request<void>('/approvals/review', { sessionId, method: 'PUT', body, activity: true })
}

export function claimApproval({ request_id, secret }: LoginApproval, signal: AbortSignal) {
  return api.authenticate(route(request_id, 'claim'), { secret }, signal)
}

export function cancelApproval({ request_id, secret }: LoginApproval) {
  return api.anonymous<void>(route(request_id, 'cancel'), { method: 'POST', body: { secret } })
}

export function liftRestriction(sessionId: string) {
  return api.request<Approval>('/approvals/lift', { sessionId, method: 'POST', activity: true })
}

export function rejectApproval(sessionId: string, id: string) {
  return api.request<void>(route(id, 'reject'), { sessionId, method: 'POST', activity: true })
}

export async function approve(id: string, sessionId?: string) {
  function post<T>(action: string, body?: Proof) {
    const path = route(id, action)
    if (sessionId) return api.request<T>(path, { method: 'POST', sessionId, body, activity: true })
    return api.anonymous<T>(path, { method: 'POST', body })
  }
  const { challenge_id, options } = await post<Options>('options')
  const credential = await getKey(options, true)
  await post<void>('approve', { challenge_id, credential })
}
