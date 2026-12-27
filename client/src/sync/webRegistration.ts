import type { WebEvents, WebRegistration, WebStatus } from '../api/webPush'
import type { Mode, Owner } from '../platform/browserPush'

export const initialEvents: WebEvents = { message: true, membership: true, security: true, incoming_call: false }

export function sameEvents(a?: WebEvents, b?: WebEvents) {
  return a?.message === b?.message && a?.membership === b?.membership &&
    a?.security === b?.security && a?.incoming_call === b?.incoming_call
}

export function applicationKey(key: string) {
  const bytes = Uint8Array.from(atob(key.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0))
  if (bytes.length !== 65 || bytes[0] !== 4) throw new Error('Invalid public key')
  return bytes
}

export function sameKey(subscription: PushSubscription, key: Uint8Array) {
  const buffer = subscription.options.applicationServerKey
  if (!buffer) return false
  const actual = new Uint8Array(buffer)
  return actual.length === key.length && actual.every((value, i) => value === key[i])
}

export function registrationBody(sub: PushSubscription, key_id: string, mode: Mode): WebRegistration {
  const { p256dh, auth } = sub.toJSON().keys ?? {}
  if (!p256dh || !auth || !sub.endpoint) throw new Error('Invalid subscription')
  return { subscription: { endpoint: sub.endpoint, keys: { p256dh, auth } }, key_id, mode }
}

// A GET may confirm a previously requested preview, but cannot confer fresh
// local consent. An old subscription alone is insufficient on a shared device.
export function confirmed(session: string, status: WebStatus, previous?: Owner, requested?: Mode): Owner {
  const binding = status.binding
  const same = previous?.session === session && previous.binding === binding?.binding_id
  const allowed = requested ? requested === 'full' : same && previous?.mode === 'full' &&
    previous?.pending !== 'hidden' && previous?.pending !== 'off'
  return {
    session, action: previous?.action ?? '', revision: status.revision,
    events: binding?.events,
    callsAvailable: !!status.incoming_call_available,
    binding: binding?.binding_id, keyId: binding?.key_id,
    manual: !!binding && !requested && (!same || !!previous?.manual || previous?.pending === 'off'),
    mode: binding?.mode === 'full' && allowed ? 'full' : 'hidden',
  }
}

// A vanished server binding may be a successful DELETE by another tab.
// Only repair the browser side of an existing, locally enabled pairing.
export function canRenew(previous: Owner | undefined, owner: Owner, permission: NotificationPermission) {
  return !!previous?.binding && owner.binding === previous.binding && owner.session === previous.session &&
    previous.pending !== 'off' && !owner.manual && permission === 'granted'
}

export function matching(status: WebStatus, request: WebRegistration) {
  return status.binding?.key_id === request.key_id && status.binding.mode === request.mode &&
    (!request.events || sameEvents(request.events, status.binding.events))
}
