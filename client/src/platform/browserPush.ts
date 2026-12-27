import { browserLock } from './browserLock.ts'
import type { WebEvents } from '../api/webPush'
import { sameEvents } from '../sync/webRegistration.ts'

// Shared with public/sw.js. This store must never contain a token, endpoint,
// key or preview. A browser has one PushManager subscription for our scope.
export const pushDatabase = 'simplechat.push.v1'
export type Mode = 'hidden' | 'full'
export type Owner = {
  session: string
  action: string
  revision: string
  binding?: string
  keyId?: string
  mode?: Mode
  events?: WebEvents
  callsAvailable?: boolean
  pending?: 'enable' | Mode | 'off' | 'events'
  since?: number
  suspended?: boolean
  changed?: boolean
  manual?: boolean
}

// Serialize only the browser operation. In particular, never wait on HTTP or
// a permission prompt while holding the session or the subscription lock.
export function withSubscription<T>(action: () => Promise<T>) {
  return browserLock(pushDatabase + '.subscription', action)
}

export function pushState<T>(action: (owner: Owner | undefined, store: IDBObjectStore) => T) {
  let timeout: ReturnType<typeof setTimeout>
  return new Promise<T>((resolve, reject) => {
    let cancelled = false
    let tx: IDBTransaction | undefined
    function fail() {
      cancelled = true
      reject(new Error('Push state unavailable'))
    }
    // Browsers can delay opening IndexedDB indefinitely. Login and logout
    // are independent of this optional store. Never run timed-out mutations.
    timeout = setTimeout(() => {
      fail()
      try { tx?.abort() } catch { /* Already complete. */ }
    }, 1500)
    const open = indexedDB.open(pushDatabase, 1)
    open.onupgradeneeded = () => open.result.createObjectStore('state')
    open.onerror = open.onblocked = fail
    open.onsuccess = () => {
      const db = open.result
      if (cancelled || !db.objectStoreNames.contains('state')) { db.close(); fail(); return }
      tx = db.transaction('state', 'readwrite')
      db.close()
      const store = tx.objectStore('state')
      const owner = store.get('owner')
      let result: T
      owner.onsuccess = () => { result = action(owner.result, store) }
      tx.oncomplete = () => resolve(result)
      tx.onabort = fail
    }
  }).finally(() => clearTimeout(timeout))
}

export function sameAction(a: Owner | undefined, b: Owner | undefined) {
  return a?.session === b?.session && a?.action === b?.action && a?.revision === b?.revision &&
    a?.pending === b?.pending && a?.suspended === b?.suspended && a?.changed === b?.changed &&
    a?.manual === b?.manual && a?.binding === b?.binding && a?.since === b?.since &&
    sameEvents(a?.events, b?.events) && a?.callsAvailable === b?.callsAvailable
}

export function saveOwner(expected: Owner | undefined, next: Owner) {
  return pushState((owner, store) => {
    if (!sameAction(owner, expected)) return false
    store.put(next, 'owner')
    if (!next.binding || next.binding !== owner?.binding || next.pending === 'off' ||
        !sameEvents(owner?.events, next.events)) store.delete('click')
    return true
  })
}

export function suspendPush(session: string) {
  return pushState((owner, store) => {
    if (owner?.session !== session) return
    store.put({ ...owner, suspended: true, action: crypto.randomUUID() }, 'owner')
    store.delete('click')
  })
}

export async function dismissPush(registration: ServiceWorkerRegistration, binding: string, keep?: WebEvents) {
  const active = await registration.getNotifications()
  for (const entry of active) {
    if (entry.data?.binding_id === binding && !keep?.[entry.data.kind as keyof WebEvents]) entry.close()
  }
}

// Called on a confirmed change of session, never on a normal page unload.
// Revocation must not depend on support for IndexedDB or on browser cleanup.
export async function discardPush(next?: string, expected?: string) {
  const old = await pushState((owner, store) => {
    if ((next && owner?.session === next) || (expected && owner?.session !== expected)) return
    store.clear()
    return owner
  })
  if (!old || !navigator.serviceWorker) return
  void withSubscription(async () => {
    const registration = await navigator.serviceWorker.getRegistration('/')
    if (!registration) return
    if (old.binding) await dismissPush(registration, old.binding).catch(() => {})
    const sub = await registration.pushManager.getSubscription()
    if (sub && !await pushState(owner => owner)) await sub.unsubscribe()
  }).catch(() => {})
}
