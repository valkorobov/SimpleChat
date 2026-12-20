import { api } from './transport'
import type { Profile } from './chat'
import type { Proof } from './factors'
import type { Pending, Purpose, Method, Step } from '../features/recovery/protocol'

type Contact = Profile & { accepted: boolean }
export type RequestInfo = Pending & { owner: Profile; voted: boolean; created_at: string; ready_at: string | null }
export type Overview = {
  remaining: number; issued_at: string | null
  contacts: Contact[]; trusted_for: Contact[]
  requests: RequestInfo[]; votes: RequestInfo[]
}
export type Codes = { batch_id: string; codes: string[] }
export type Progress = { approved: boolean; ready_at: string | null }
export type Setup = {
  session: string; expires_at: string; codes: string[]; totp_secret: string | null
  password_required: boolean; passkey_required: boolean
  passkey_challenge_id: string | null; passkey_options: Record<string, unknown> | null
}

export function recoverySettings(sessionId: string) {
  function post<T = void>(path: string, body?: unknown) {
    return api.request<T>('/recovery' + path, { method: 'POST', sessionId, activity: true, body })
  }
  return {
    overview: (signal: AbortSignal) => api.request<Overview>('/recovery', { sessionId, signal }),
    issue: (proof: Proof) => post<Codes>('/codes', { proof }),
    confirm: (batch_id: string) => post('/codes/confirm', { batch_id }),
    invite: (account_id: string, proof: Proof) => post('/contacts', { account_id, proof }),
    contact: (id: string, action: 'accept' | 'decline' | 'remove', proof: Proof) =>
      post('/contacts/' + id + '/' + action, { proof }),
    vote: (id: string, action: 'approve' | 'withdraw', proof: Proof) =>
      post('/requests/' + id + '/' + action, { proof }),
    cancel: (id: string) => post('/requests/' + id + '/cancel'),
  }
}

// These routes are independent of normal authentication, even on a trusted device.
export function startRecovery(login: string, method: Method, purpose: Purpose, public_key: string) {
  return api.anonymous<Pick<Pending, 'request_id' | 'phrase' | 'expires_at'>>('/recovery/start', {
    method: 'POST', body: { login, method, purpose, public_key },
  })
}

export function submitStep<T>(id: string, action: Step, body: { payload: string; signature: string }) {
  return api.anonymous<T>('/recovery/' + id + '/' + action, { method: 'POST', body })
}

export function deviceOptions(id: string) {
  return api.anonymous<{ challenge_id: string; options: Record<string, unknown> }>(
    '/recovery/' + id + '/device-options', { method: 'POST' })
}

export function confirmDevice(id: string, challenge_id: string, credential: Record<string, unknown>) {
  return api.anonymous<void>('/recovery/' + id + '/device', {
    method: 'POST', body: { challenge_id, credential },
  })
}
