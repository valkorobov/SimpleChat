import type { Proof } from './factors'
import type { components } from './generated/schema'
import { api } from './transport'

type Schema = components['schemas']
export type Device = Schema['SessionDevice']
export type DevicePage = Schema['SessionList']
export type SecurityEvent = Schema['SecurityEventResponse']
export type SecurityPage = Schema['SecurityPageResponse']

export function listDevices(sessionId: string, signal?: AbortSignal) {
  return api.request<DevicePage>('/sessions', { sessionId, signal })
}

export function revokeDevice(sessionId: string, target: string, proof?: Proof) {
  // Only logout() may end the current session and clear its local credentials.
  if (target === sessionId) throw new Error('Use logout for the current session')
  if (proof) {
    const body: Schema['RevokeRequest'] = { target: target === 'others' ? null : target, proof }
    return api.request<void>('/approvals/revoke', { sessionId, method: 'POST', activity: true, body })
  }
  return api.request<void>('/sessions/' + encodeURIComponent(target), {
    sessionId, method: 'DELETE', activity: true,
  })
}

export function getSecurityEvents(sessionId: string, important: boolean, before?: number, signal?: AbortSignal) {
  const cursor = before === undefined ? '' : '&before=' + before
  return api.request<SecurityPage>('/security/events?important=' + important + cursor, { sessionId, signal })
}

export function getSecurityEvent(sessionId: string, eventId: number, signal?: AbortSignal) {
  return api.request<SecurityEvent>('/security/events/' + eventId, { sessionId, signal })
}

export function markSecurityRead(sessionId: string, eventId: number, signal?: AbortSignal) {
  const body: Schema['SecurityReadRequest'] = { event_id: eventId }
  return api.request<void>('/security/read', { sessionId, signal, method: 'PUT', activity: true, body })
}
