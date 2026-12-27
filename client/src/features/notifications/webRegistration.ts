import { api, ApiError } from '../../api/transport'
import { registerWeb, removeWeb, webStatus, type WebEvents, type WebRegistration, type WebStatus } from '../../api/webPush'
import {
  discardPush, dismissPush, pushDatabase, pushState, sameAction, saveOwner, withSubscription, type Owner,
} from '../../platform/browserPush'
import { applicationKey, canRenew, confirmed, initialEvents, matching, registrationBody, sameKey } from '../../sync/webRegistration'

export type State = 'checking' | 'install' | 'unsupported' | 'blocked' | 'unconfigured' | 'off' |
  'updating' | 'enabled' | 'renew' | 'failed' | 'disabling' | 'hiding' | 'waiting'

export type Settings = {
  status: State
  preview?: boolean
  events?: WebEvents
  calls?: 'available' | 'update' | 'disabled'
  setEvents?(events: WebEvents): void
  enable?(): void
  disable?(): void
  setPreview?(enabled: boolean): void
}

// A waiting worker cannot handle a push. Ask only the active one, and keep
// the original three categories working while older windows are still open.
async function handlesCalls(worker: ServiceWorker | null) {
  if (!worker || typeof MessageChannel === 'undefined') return false
  const { port1, port2 } = new MessageChannel()
  try {
    return await browserTask(new Promise<boolean>(resolve => {
      port1.onmessage = event => resolve(event.data?.incoming_call === 1)
      worker.postMessage({ type: 'push.capabilities' }, [port2])
    }), 1500)
  } catch { return false }
  finally { port1.close() }
}

// Chrome may need a minute to provision its first browser subscription.
const subscribeTimeout = 120_000

function unsupported() {
  const apple = /iPhone|iPad|iPod/.test(navigator.userAgent) ||
    (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)
  if (apple && !matchMedia('(display-mode: standalone)').matches &&
    !(navigator as Navigator & { standalone?: boolean }).standalone) return 'install'
  if (!window.isSecureContext || !navigator.serviceWorker || !window.indexedDB ||
    !window.Notification || !window.PushManager || !window.ServiceWorkerRegistration?.prototype.showNotification) {
    return 'unsupported'
  }
}

function temporary(reason: unknown) {
  return reason instanceof ApiError && (reason.status === 0 || reason.status >= 500 || reason.status === 429)
}

// PushManager can remain pending indefinitely when the system push service
// is unreachable. A late subscription is never sent with a stale action.
function browserTask<T>(operation: Promise<T>, milliseconds = 10_000) {
  let timeout: ReturnType<typeof setTimeout>
  const deadline = new Promise<never>((_, reject) => {
    timeout = setTimeout(() => reject(new Error('Browser push unavailable')), milliseconds)
  })
  return Promise.race([operation, deadline]).finally(() => clearTimeout(timeout))
}

export function webNotifications(session: string, render: (settings: Settings) => void) {
  const controller = new AbortController()
  const { signal } = controller
  const current = () => !signal.aborted && api.current()?.session_id === session
  const owns = async (owner: Owner) => current() && await pushState(value => sameAction(value, owner)) && current()
  let channel: BroadcastChannel | undefined
  try { channel = new BroadcastChannel(pushDatabase) } catch { /* Use storage events. */ }
  let registration: ServiceWorkerRegistration
  let server: WebStatus
  let draft = initialEvents
  let capable: ServiceWorker | undefined
  let checking = false
  let saving = false
  let scheduled = false
  let recover = false
  let retryPending: ReturnType<typeof setTimeout> | undefined

  function announce() {
    if (!current()) return
    if (channel) channel.postMessage('changed')
    else {
      try { localStorage.setItem(pushDatabase, crypto.randomUUID()) } catch { /* Reconcile on focus. */ }
    }
  }

  function display(status: State, owner?: Owner) {
    if (!current()) return
    const enabled = status === 'enabled' || (status === 'failed' && owner?.mode === 'full')
    const calls = !server?.incoming_call_available ? 'disabled'
      : capable && capable === registration?.active ? 'available' : 'update'
    const events = server?.supports_events && owner &&
      ['off', 'renew', 'enabled', 'updating', 'waiting'].includes(status)
      ? owner.events ?? draft : undefined
    render({
      status, events, calls,
      setEvents: events && owner && (status === 'enabled' || status === 'off')
        ? next => {
          if (next.incoming_call && !events.incoming_call && calls !== 'available') return
          if (status === 'enabled') run(owner, 'events', undefined, next)
          else { draft = next; display(status, owner) }
        } : undefined,
      enable: owner && (status === 'off' || status === 'renew') && (!events || Object.values(events).some(Boolean))
        ? () => enable(owner) : undefined,
      disable: owner && (owner.binding || owner.pending === 'enable') && owner.pending !== 'off' &&
        !(saving && status === 'updating')
        ? () => run(owner, 'off') : undefined,
      preview: enabled || (status === 'updating' && !!owner?.binding)
        ? owner?.mode === 'full' && owner?.pending !== 'hidden' : undefined,
      setPreview: enabled && owner ? value => run(owner, value ? 'full' : 'hidden') : undefined,
    })
  }

  async function unsubscribe(owner: Owner, specific?: PushSubscription) {
    await withSubscription(async () => {
      const currentSub = await browserTask(registration.pushManager.getSubscription())
      if (currentSub && (!specific || specific.endpoint === currentSub.endpoint) && await owns(owner)) {
        await browserTask(currentSub.unsubscribe())
      }
    })
  }

  async function put(owner: Owner, body: WebRegistration) {
    const send = () => registerWeb(session, owner.revision, body, signal)
    try { return await send() }
    catch (error) {
      // A lost response may mean a successful PUT. Never upgrade a stale
      // request to another tab's revision, even after reading it back.
      if (!temporary(error) || !await owns(owner)) throw error
      const result = await webStatus(session, signal)
      if (!await owns(owner)) throw error
      if (result.revision === owner.revision && result.available) return send()
      if (matching(result, body)) return result
      throw error
    }
  }

  async function commit(owner: Owner, status: WebStatus, requested?: WebRegistration['mode']) {
    if (!current()) return
    const next = confirmed(session, status, owner, requested)
    next.callsAvailable &&= !!capable && capable === registration.active
    if (!await saveOwner(owner, next)) { scheduled = true; return }
    server = status
    draft = initialEvents
    display(!status.available ? 'unconfigured' : Notification.permission === 'denied' ? 'blocked' :
      next.binding ? 'enabled' : 'off', next)
    announce()
  }

  async function change(previous: Owner, pending: NonNullable<Owner['pending']>,
    subscription?: Promise<PushSubscription>, events?: WebEvents) {
    const owner: Owner = { ...previous, action: crypto.randomUUID(), pending, since: Date.now(),
      events: events ?? previous.events }
    if (!await saveOwner(previous, owner)) { scheduled = true; return }
    announce()
    display(pending === 'off' ? 'disabling' : 'updating', owner)
    let created: PushSubscription | undefined
    try {
      if (pending === 'off') {
        if (owner.binding) void dismissPush(registration, owner.binding).catch(() => {})
        if (!await owns(owner)) return
        await removeWeb(session, owner.revision, signal)
        await unsubscribe(owner).catch(() => {})
        await commit(owner, await webStatus(session, signal))
        return
      }
      if (pending === 'events' && owner.binding) {
        void dismissPush(registration, owner.binding, owner.events).catch(() => {})
      }
      if (subscription) created = await browserTask(subscription, subscribeTimeout)
      const sub = created ?? await browserTask(registration.pushManager.getSubscription())
      const key = server.vapid
      if (!sub || !key || !sameKey(sub, applicationKey(key.public_key))) throw new Error('Subscription changed')
      if (!await owns(owner)) {
        scheduled = true
        return
      }
      const mode = pending === 'enable' || pending === 'events' ? owner.mode ?? 'hidden' : pending
      const body = registrationBody(sub, key.key_id, mode)
      if (server.supports_events && owner.events) {
        if (owner.events.incoming_call && !server.binding?.events?.incoming_call &&
            (!capable || capable !== registration.active || !server.incoming_call_available)) {
          throw new Error('Call notifications unavailable')
        }
        body.events = owner.events
      }
      const result = await put(owner, body)
      if (!matching(result, body)) throw new Error('Subscription not confirmed')
      await commit(owner, result, mode)
    } catch (error) {
      if (!await owns(owner)) { scheduled = true; return }
      if (pending === 'off' || (created && !previous.binding)) await unsubscribe(owner, created).catch(() => {})
      if ((pending === 'off' || pending === 'hidden' || pending === 'events') && temporary(error)) {
        // Keep local denial effective offline. A different tab going online
        // can finish this exact revision without needing the original tab.
        const waiting = { ...owner, since: 0 }
        if (await saveOwner(owner, waiting)) {
          display(pending === 'off' ? 'disabling' : pending === 'hidden' ? 'hiding' : 'waiting', waiting)
        }
        else scheduled = true
        return
      }
      const rollback = { ...previous, action: owner.action, pending: undefined, since: undefined,
        manual: pending === 'enable' || pending === 'off' || previous.manual,
        mode: pending === 'hidden' || pending === 'off' ? 'hidden' as const : previous.mode }
      if (!await saveOwner(owner, rollback)) { scheduled = true; return }
      announce()
      if (error instanceof ApiError && error.status === 409) { scheduled = true; return }
      display(Notification.permission === 'denied' ? 'blocked'
        : pending === 'enable' && Notification.permission === 'default' ? 'off'
        : pending === 'enable' && previous.binding ? 'renew' : 'failed', rollback)
    }
  }

  function run(owner: Owner, pending: NonNullable<Owner['pending']>, result?: Promise<PushSubscription>,
    events?: WebEvents) {
    if (!current() || saving) return
    saving = true
    void change(owner, pending, result, events).catch(() => display('failed')).finally(() => {
      saving = false
      if (scheduled) refresh()
    })
  }

  function enable(owner: Owner) {
    if (!current() || saving || !server.vapid) return
    // Keep subscribe in the original click call stack, including on Safari.
    try {
      const subscription = registration.pushManager.subscribe({
        userVisibleOnly: true, applicationServerKey: applicationKey(server.vapid.public_key),
      })
      // A synchronous permission denial can settle before the IDB transaction.
      void subscription.catch(() => {})
      run(owner, 'enable', subscription, server.supports_events ? owner.events ?? draft : undefined)
    } catch {
      const next = { ...owner, manual: true }
      void saveOwner(owner, next).then(saved => {
        if (saved) display(owner.binding ? 'renew' : 'failed', next)
      }).catch(() => display('failed'))
    }
  }

  async function check(restore: boolean) {
    const unavailable = unsupported()
    if (unavailable) return display(unavailable)
    let previous = await pushState(owner => owner)
    if (!current()) return
    if (previous && previous.session !== session) {
      // Storage may have recovered after an earlier failed cleanup. Only the
      // server-confirmed current session may discard a mismatched owner.
      if ((await api.restore())?.session_id !== session || !current()) return
      await discardPush(session, previous.session)
      previous = await pushState(owner => owner)
      if (previous && previous.session !== session) return display('failed')
    }
    // A previous tab may have closed mid-logout. Only an authoritative session
    // check can resume previews, even when the owner record looks recent.
    if (previous?.suspended && !restore && (await api.restore())?.session_id !== session) return
    if (!current()) return
    const status = await webStatus(session, signal).catch(error => {
      if (!registration || !previous?.binding || previous.suspended || !temporary(error)) throw error
      display(previous.pending === 'off' ? 'disabling' : previous.pending === 'hidden' ? 'hiding'
        : previous.pending === 'events' ? 'waiting' : 'failed', previous)
      return undefined
    })
    if (!status || !current()) return
    if (!status.available && !status.binding && !previous?.binding) return display('unconfigured')
    if (!registration) {
      await browserTask(navigator.serviceWorker.register('/sw.js', { scope: '/', updateViaCache: 'none' }))
      registration = await browserTask(navigator.serviceWorker.ready)
    }
    const active = registration.active
    if (status.incoming_call_available && active && capable !== active && await handlesCalls(active)) capable = active
    if (!status.incoming_call_available || capable !== registration.active) {
      if (draft.incoming_call) draft = { ...draft, incoming_call: false }
    }
    const sub = await withSubscription(() => browserTask(registration.pushManager.getSubscription()))
    if (!current() || saving) return
    server = status
    const key = status.vapid
    if (previous?.pending && !previous.suspended) {
      const remaining = (previous.since ?? 0) + (previous.pending === 'enable' ? subscribeTimeout + 30_000 : 30_000) - Date.now()
      // Another tab can observe the updated server revision before its owner
      // has received the PUT. Let that owner commit the local consent first.
      if (remaining > 0) {
        retryPending = setTimeout(sync, Math.min(30_000, remaining))
        display(previous.pending === 'off' ? 'disabling' : 'updating', previous)
        return
      }
      if (previous.revision === status.revision &&
          (previous.pending === 'off' || (sub && status.available && (previous.pending === 'hidden' ||
            (previous.pending === 'events' && status.supports_events))))) {
        run(previous, previous.pending)
        return
      }
    }
    const owner = confirmed(session, status, previous)
    owner.callsAvailable &&= !!capable && capable === registration.active
    if (!await saveOwner(previous, owner)) { scheduled = true; return }
    if (Notification.permission === 'denied' || (owner.binding && Notification.permission !== 'granted')) {
      if (owner.binding) return run(owner, 'off')
      if (sub) await unsubscribe(owner, sub)
      return display(Notification.permission === 'denied' ? 'blocked' : 'off', owner)
    }
    if (!status.available || !key) return display('unconfigured', owner)
    const renew = canRenew(previous, owner, Notification.permission)
    const different = sub && !sameKey(sub, applicationKey(key.public_key))
    if (sub && (different || !owner.binding || !previous?.binding)) await unsubscribe(owner, sub)
    if (!await owns(owner)) { scheduled = true; return }
    if (!renew) return display(owner.binding ? 'renew' : 'off', owner)
    if (!sub || different || previous?.changed || owner.keyId !== key.key_id) {
      enable(owner)
      return
    }
    display('enabled', owner)
  }

  function refresh(restore = false) {
    if (!current()) return
    recover ||= restore
    if (checking || saving) { scheduled = true; return }
    clearTimeout(retryPending)
    scheduled = false
    checking = true
    const resume = recover
    recover = false
    void check(resume).catch(error => {
      if (current()) display(error instanceof ApiError && error.status === 404 ? 'unconfigured' : 'failed')
    }).finally(() => {
      checking = false
      if (scheduled && !saving) refresh()
    })
  }

  const sync = () => refresh()
  const changed = (event: StorageEvent) => { if (event.key === pushDatabase) sync() }
  const retryLogout = () => {
    void api.restore().then(active => {
      if (active?.session_id === session) refresh(true)
    }).catch(() => display('failed'))
  }
  if (channel) channel.onmessage = sync
  window.addEventListener('storage', changed)
  window.addEventListener('focus', sync)
  window.addEventListener('online', sync)
  refresh()
  return {
    sync, retryLogout,
    stop() {
      controller.abort()
      clearTimeout(retryPending)
      channel?.close()
      window.removeEventListener('storage', changed)
      window.removeEventListener('focus', sync)
      window.removeEventListener('online', sync)
    },
  }
}
