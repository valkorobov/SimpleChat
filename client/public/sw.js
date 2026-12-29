// A notification is only a hint. The authenticated page decides whether
// a chat or journal entry is still accessible. Never fetch or cache here.
'use strict'

const database = 'simplechat.push.v1'
const uuid = value => typeof value === 'string' && /^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i.test(value)

function update(change) {
  let timeout
  return new Promise((resolve, reject) => {
    let failed = false
    const fail = () => {
      failed = true
      reject(new Error('Push state unavailable'))
    }
    // Display a generic notification even if the private store is stalled.
    timeout = setTimeout(fail, 1500)
    const open = indexedDB.open(database, 1)
    open.onupgradeneeded = () => open.result.createObjectStore('state')
    open.onerror = open.onblocked = fail
    open.onsuccess = () => {
      const db = open.result
      if (failed || !db.objectStoreNames.contains('state')) { db.close(); fail(); return }
      const tx = db.transaction('state', 'readwrite')
      db.close()
      const store = tx.objectStore('state')
      const owner = store.get('owner')
      const click = store.get('click')
      let result
      click.onsuccess = () => {
        if (failed) return
        if (click.result && !(click.result.expires > Date.now())) store.delete('click')
        result = change(store, owner.result, click.result)
      }
      tx.oncomplete = () => resolve(result)
      tx.onabort = () => reject(tx.error)
    }
  }).finally(() => clearTimeout(timeout))
}

function target(data, owner) {
  if (!owner || owner.suspended || owner.manual || owner.pending === 'off' || !uuid(data?.binding_id) ||
      owner.binding !== data.binding_id) return
  const { kind, binding_id, event_id, chat_id, membership_id } = data
  if (owner.events?.[kind] === false) return
  if (kind === 'room' && uuid(data.room_id) && owner.events?.message !== false) {
    return { kind, room_id: data.room_id, binding_id }
  }
  if (kind === 'incoming_call') {
    const { call_id, expires_at, revision } = data
    // On a late click the page can explain that the call has ended. A
    // previous consent, another binding or a revoked category grants nothing.
    if (owner.pending || !owner.callsAvailable || !owner.events?.incoming_call ||
        owner.revision !== revision || !uuid(call_id) || typeof expires_at !== 'string' ||
        !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$/.test(expires_at) ||
        !Number.isFinite(Date.parse(expires_at)) || Date.parse(expires_at) > Date.now() + 60_000) return
    return { kind, call_id, binding_id, revision, expires_at }
  }
  if (kind === 'security' && Number.isSafeInteger(event_id) && event_id > 0) return { kind, binding_id, event_id }
  if ((kind === 'message' || kind === 'membership') && uuid(chat_id) && uuid(membership_id)) {
    return { kind, binding_id, chat_id, membership_id }
  }
}

async function notify(event) {
  let payload, state, timeout
  try {
    payload = event.data.json()
    // A blocked IndexedDB open still needs a visible, generic notification.
    state = await Promise.race([
      update((_, current) => current),
      new Promise(resolve => { timeout = setTimeout(resolve, 750) }),
    ])
  } catch { /* Still display a neutral notification when private storage is unavailable. */ }
  finally { clearTimeout(timeout) }
  const valid = payload?.v === 1 && uuid(payload.job_id) && typeof payload.revision === 'string' &&
    payload.revision.length > 0 && (payload.kind !== 'security' || typeof payload.login === 'boolean')
  const active = payload?.kind !== 'incoming_call' || (
    (payload.requested_media === 'audio' || payload.requested_media === 'video') &&
    Date.parse(payload.expires_at) > Date.now())
  const data = valid && active ? target(payload, state) : undefined
  const detailed = data && data.kind !== 'room' && state.mode === 'full' && !state.pending && state.revision === payload.revision &&
    typeof payload.title === 'string' && payload.title && typeof payload.body === 'string' && payload.body
  const neutral = data?.kind === 'incoming_call' ? payload.requested_media === 'video'
    ? 'Входящий видеозвонок' : 'Входящий аудиозвонок'
    : data?.kind === 'room' ? 'Приглашение в групповой звонок'
    : data?.kind === 'security' ? payload.login ? 'Новый вход в SimpleChat' : 'Событие безопасности'
    : data?.kind === 'membership' ? 'Состав группы изменился' : 'Новое сообщение'
  const title = detailed ? payload.title : data ? 'SimpleChat' : 'Уведомление SimpleChat'
  await self.registration.showNotification(title, {
    body: detailed ? payload.body : data ? neutral : '',
    icon: '/icons/simplechat-192.png',
    tag: valid ? 'simplechat-' + payload.job_id : undefined,
    renotify: false,
    data: data ?? null,
  })
}

function appWindow(client) {
  const url = new URL(client.url)
  return url.origin === self.location.origin && client.frameType !== 'nested' &&
    (url.pathname === '/' || /^\/chats(?:\/|$)/.test(url.pathname))
}

let latest
async function openNotification(notification) {
  notification.close()
  const id = latest = crypto.randomUUID()
  const expires = Date.now() + 60_000
  const windows = (await self.clients.matchAll({ type: 'window', includeUncontrolled: true })).filter(appWindow)
  const existing = windows.find(client => client.focused) ?? windows.find(client => client.visibilityState === 'visible') ?? windows[0]
  if (id !== latest) return
  const selected = existing ? await existing.focus() : await self.clients.openWindow('/chats')
  if (!selected || !appWindow(selected) || id !== latest) return
  const written = await update((store, owner) => {
    if (id !== latest || expires <= Date.now()) return false
    const hint = target(notification.data, owner)
    if (!hint) return false
    store.put({ id, hint, expires, client: selected.id }, 'click')
    return true
  })
  // The page can become ready before openWindow resolves. Whichever signal
  // arrives first, a claim removes the hint in the same transaction.
  if (written) selected.postMessage({ type: 'push.ready' })
}

self.addEventListener('push', event => event.waitUntil(notify(event)))
self.addEventListener('notificationclick', event => event.waitUntil(openNotification(event.notification)))
self.addEventListener('message', event => {
  const client = event.source
  if (!client || client.type !== 'window' || !appWindow(client)) return
  if (event.data?.type === 'push.capabilities') {
    event.ports[0]?.postMessage({ incoming_call: 1 })
    return
  }
  if (event.data?.type !== 'push.claim') return
  event.waitUntil(update((store, owner, click) => {
    if (!click || click.client !== client.id) return
    store.delete('click')
    const hint = target(click.hint, owner)
    if (click.expires > Date.now() && hint) return { type: 'push.open', hint, expires: click.expires, id: click.id }
  }).then(message => { if (message) client.postMessage(message) }))
})
self.addEventListener('pushsubscriptionchange', event => event.waitUntil((async () => {
  await update((store, owner) => {
    if (owner?.binding && !owner.pending) store.put({ ...owner, changed: true }, 'owner')
  })
  const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true })
  for (const client of windows.filter(appWindow)) client.postMessage({ type: 'push.changed' })
})()))
