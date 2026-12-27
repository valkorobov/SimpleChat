import type { components } from './generated/schema'
import { api } from './transport'

type Schema = components['schemas']
export type WebStatus = Schema['WebPushStatus']
export type WebRegistration = Schema['WebPushRegistration']
export type WebEvents = NonNullable<WebRegistration['events']>
const path = '/notifications/web'

export function webStatus(sessionId: string, signal?: AbortSignal) {
  return api.request<WebStatus>(path, { sessionId, signal })
}

export function registerWeb(sessionId: string, revision: string, body: WebRegistration, signal: AbortSignal) {
  return api.request<WebStatus>(path, {
    method: 'PUT', sessionId, body, signal, headers: { 'X-Binding-Revision': revision },
  })
}

export function removeWeb(sessionId: string, revision: string, signal: AbortSignal) {
  return api.request<void>(path, {
    method: 'DELETE', sessionId, signal, headers: { 'X-Binding-Revision': revision },
  })
}
