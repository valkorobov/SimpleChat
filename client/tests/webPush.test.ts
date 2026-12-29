import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { runInNewContext } from 'node:vm'
import type { WebStatus } from '../src/api/webPush'
import type { Owner } from '../src/platform/browserPush'
import { applicationKey, canRenew, confirmed, matching, registrationBody, sameKey } from '../src/sync/webRegistration.ts'

const key = Buffer.alloc(65, 255)
key[0] = 4
const public_key = key.toString('base64url')
const events = { message: true, membership: true, security: true, incoming_call: false }
const binding = { binding_id: crypto.randomUUID(), mode: 'full', key_id: 'beta', events } as const
const status: WebStatus = { available: true, binding, revision: 'r1', vapid: { key_id: 'new', public_key },
  supports_events: true, incoming_call_available: true }
const first = confirmed('alice', status, undefined, 'full')

test('a browser registration carries only base64url keys and the active VAPID version', () => {
  const sub = {
    endpoint: 'https://push.invalid/test',
    options: { applicationServerKey: applicationKey(public_key).buffer },
    toJSON: () => ({ expirationTime: 123, keys: { auth: 'test', p256dh: public_key, other: 'ignored' } }),
  } as unknown as PushSubscription
  assert.ok(sameKey(sub, key))
  assert.equal(sameKey(sub, Buffer.alloc(65, 4)), false)
  assert.throws(() => applicationKey('AQ'))
  assert.throws(() => applicationKey(Buffer.alloc(65, 2).toString('base64url')))
  const body = registrationBody(sub, 'new', 'full')
  assert.deepEqual(body, { key_id: 'new', mode: 'full', subscription: {
    endpoint: sub.endpoint, keys: { auth: 'test', p256dh: public_key },
  } })
  assert.equal(matching(status, body), false)
  assert.ok(matching(status, { ...body, key_id: 'beta' }))
  assert.equal(matching(status, { ...body, key_id: 'beta', mode: 'hidden' }), false)
})

test('GET alone cannot enable previews after an account switch, local refusal or replacement', () => {
  assert.equal(first.mode, 'full')
  assert.equal(confirmed('alice', status, first).mode, 'full')
  assert.equal(confirmed('alice', status).mode, 'hidden')
  assert.equal(confirmed('bob', status, first).mode, 'hidden')
  assert.equal(confirmed('alice', status, { ...first, pending: 'hidden' }).mode, 'hidden')
  assert.equal(confirmed('alice', status, { ...first, pending: 'off' }).mode, 'hidden')
  assert.equal(confirmed('alice', status, { ...first, binding: crypto.randomUUID() }).mode, 'hidden')
  assert.equal(confirmed('alice', { ...status, binding: null }, first).binding, undefined)
  assert.equal(JSON.stringify(first).includes(public_key), false)
})

test('confirmation of a lost PUT requires the same categories, key and preview mode', () => {
  const sub = { endpoint: 'https://push.invalid/test', keys: { p256dh: public_key, auth: 'test' } }
  const request = { key_id: binding.key_id, mode: binding.mode, subscription: sub, events }
  assert.ok(matching(status, request))
  assert.equal(matching(status, { ...request, events: { ...events, incoming_call: true } }), false)
  assert.equal(matching(status, { ...request, events: { ...events, message: false } }), false)
})

test('only an existing subscription for this session can renew without a new gesture', () => {
  const live = confirmed('alice', status, first)
  assert.ok(canRenew(first, live, 'granted'))
  for (const permission of ['default', 'denied'] as const) assert.equal(canRenew(first, live, permission), false)
  const deleted = confirmed('alice', { ...status, revision: 'r2', binding: null }, first)
  assert.equal(canRenew(first, deleted, 'granted'), false)
  assert.equal(canRenew({ ...first, pending: 'off' }, live, 'granted'), false)
  const conflict = confirmed('alice', status, { ...first, pending: 'off' })
  assert.equal(canRenew(conflict, confirmed('alice', status, conflict), 'granted'), false)
  assert.equal(canRenew(first, confirmed('bob', status, first), 'granted'), false)
  const manual = confirmed('alice', status, { ...first, manual: true })
  assert.equal(canRenew(first, manual, 'granted'), false)
  assert.equal(canRenew(first, confirmed('alice', status, manual), 'granted'), false)
  assert.ok(canRenew(manual, confirmed('alice', status, manual, 'hidden'), 'granted'))
})

const message = {
  v: 1, job_id: crypto.randomUUID(), binding_id: binding.binding_id, revision: 'r1',
  kind: 'message', chat_id: crypto.randomUUID(), membership_id: crypto.randomUUID(),
  title: 'Анна', body: 'Доброе утро', url: '/not-a-route', action: 'ignored',
}

// Execute the deployed worker, replacing only the IDB transaction and browser APIs.
function worker(initial?: Owner, cold = false) {
  const entries = new Map<string, unknown>([['owner', initial]])
  const handlers: Record<string, (event: unknown) => void> = {}
  const notifications: Array<{ title: string; options: NotificationOptions & { renotify?: boolean } }> = []
  const replies: Array<{ type: string; hint?: unknown }> = []
  const page = {
    id: 'tab', type: 'window', url: 'https://chat.test/chats', focused: true,
    focus: async () => page, postMessage: (value: { type: string }) => replies.push(structuredClone(value)),
  }
  const api = {
    location: new URL(page.url),
    clients: {
      matchAll: async () => cold ? [] : [page],
      openWindow: async (url: string) => {
        assert.equal(url, '/chats')
        return page
      },
    },
    addEventListener: (type: string, handler: (event: unknown) => void) => { handlers[type] = handler },
    registration: {
      showNotification: (title: string, options: NotificationOptions) => notifications.push({ title, options: structuredClone(options) }),
    },
  }
  const store = {
    put: (entry: unknown, key: string) => entries.set(key, entry),
    delete: (key: string) => entries.delete(key),
  }
  const context = { self: api, URL, crypto, setTimeout, clearTimeout, update: async () => {} }
  runInNewContext(readFileSync('public/sw.js', 'utf8'), context)
  Object.assign(context, { update: async (change: (...args: unknown[]) => unknown) =>
    change(store, entries.get('owner'), entries.get('click')) })
  async function dispatch(type: string, event: object) {
    let pending: Promise<void> | undefined
    handlers[type]({ ...event, waitUntil(task: Promise<void>) { pending = task } })
    assert.ok(pending)
    await pending
  }
  return {
    entries, replies, page,
    push: async (payload: unknown) => {
      await dispatch('push', { data: { json: () => payload } })
      return notifications.at(-1)!
    },
    click: (data: unknown) => dispatch('notificationclick', { notification: { data, close() {} } }),
    claim: (source = page) => dispatch('message', { source, data: { type: 'push.claim' } }),
  }
}

test('the worker checks local consent on every delivery, including delayed full → hidden → full', async () => {
  const sw = worker(first)
  const shown = await sw.push(message)
  assert.equal(shown.title, message.title)
  assert.equal(shown.options.body, message.body)
  assert.deepEqual(shown.options.data, {
    binding_id: message.binding_id, kind: 'message', chat_id: message.chat_id, membership_id: message.membership_id,
  })
  sw.entries.set('owner', { ...first, pending: 'hidden' })
  assert.equal((await sw.push(message)).options.body, 'Новое сообщение')
  sw.entries.set('owner', { ...first, revision: 'r3' })
  const delayed = await sw.push(message)
  assert.equal(delayed.options.body, 'Новое сообщение')
  assert.equal(delayed.options.tag, shown.options.tag)
  assert.equal(delayed.options.renotify, false)
  assert.equal((await sw.push({ ...message, kind: 'membership' })).options.body, 'Состав группы изменился')
  const security = { ...message, kind: 'security', event_id: 17, login: true }
  assert.equal((await sw.push(security)).options.body, 'Новый вход в SimpleChat')
  assert.equal((await sw.push({ ...security, login: false })).options.body, 'Событие безопасности')
})

test('room invitations are scoped to message consent and never retain the link, name or media grants', async () => {
  const sw = worker(first)
  const room_id = crypto.randomUUID()
  const data = { ...message, kind: 'room', room_id, code: 'secret', token: 'secret' }
  const notification = await sw.push(data)
  assert.deepEqual({ ...notification.options.data }, { binding_id: message.binding_id, kind: 'room', room_id })
  await sw.click(notification.options.data)
  sw.entries.set('owner', { ...first, events: { ...events, message: false } })
  await sw.claim()
  assert.equal(sw.replies.some(r => r.type === 'push.open'), false)
  assert.equal((await sw.push(data)).options.data, null)
})

test('only an opted-in browser receives a live call hint and only one window can claim it', async () => {
  const owner = { ...first, events: { ...events, incoming_call: true } }
  const sw = worker(owner, true)
  const call = {
    ...message, kind: 'incoming_call', call_id: crypto.randomUUID(), requested_media: 'video',
    expires_at: new Date(Date.now() + 25_000).toISOString(), title: 'Входящий видеозвонок', body: 'Борис',
  }
  const shown = await sw.push(call)
  assert.equal(shown.title, call.title)
  assert.equal(shown.options.body, call.body)
  const data = shown.options.data
  assert.deepEqual(data, { kind: 'incoming_call', call_id: call.call_id, binding_id: first.binding,
    revision: first.revision, expires_at: call.expires_at })
  await sw.click(data)
  await sw.claim()
  await sw.claim()
  assert.deepEqual(sw.replies.filter(r => r.type === 'push.open').map(r => r.hint), [data])
  sw.entries.set('owner', { ...owner, mode: 'hidden' })
  assert.equal((await sw.push(call)).options.body, 'Входящий видеозвонок')
  assert.equal((await sw.push({ ...call, requested_media: 'audio' })).options.body, 'Входящий аудиозвонок')
  for (const invalid of [{ ...call, expires_at: new Date(Date.now() - 1000).toISOString() },
    { ...call, expires_at: new Date(Date.now() + 10_000).toUTCString() },
    { ...call, requested_media: 'screen' }, { ...call, call_id: 'bad' }, { ...call, revision: 'earlier' }]) {
    assert.equal((await sw.push(invalid)).options.data, null)
  }
  for (const disabled of [first, { ...owner, callsAvailable: false }, { ...owner, suspended: true },
    { ...owner, pending: 'events' }, { ...owner, revision: 'later' }]) {
    sw.entries.set('owner', disabled)
    const neutral = await sw.push(call)
    assert.equal(neutral.options.data, null)
    assert.equal(neutral.options.body, '')
  }
})

test('category opt-out blocks outstanding messages and pending clicks before the next sync', async () => {
  const sw = worker(first)
  const item = await sw.push(message)
  await sw.click(item.options.data)
  sw.entries.set('owner', { ...first, events: { ...events, message: false }, pending: 'events' })
  await sw.claim()
  assert.equal(sw.replies.some(r => r.type === 'push.open'), false)
  assert.equal((await sw.push(message)).options.data, null)
})

test('invalid targets, unknown versions and stale bindings produce a generic notification', async () => {
  const sw = worker(first)
  for (const payload of [null, { ...message, v: 2 }, { ...message, chat_id: '/admin' },
    { ...message, binding_id: crypto.randomUUID() }, { ...message, kind: 'security', event_id: 1.1, login: true }]) {
    const { title, options } = await sw.push(payload)
    assert.equal(title, 'Уведомление SimpleChat')
    assert.equal(options.data, null)
    assert.equal(options.body, '')
  }
  sw.entries.set('owner', { ...first, suspended: true })
  assert.equal((await sw.push(message)).options.data, null)
  sw.entries.set('owner', { ...first, pending: 'off' })
  assert.equal((await sw.push(message)).options.data, null)
  sw.entries.set('owner', { ...first, manual: true })
  assert.equal((await sw.push(message)).options.data, null)
})

test('a cold launch uses the chat list and retains only the newest target until the page is ready', async () => {
  const sw = worker(first, true)
  const { options } = await sw.push(message)
  await sw.click(options.data)
  const login = await sw.push({ ...message, kind: 'security', event_id: 7, login: true })
  await sw.click(login.options.data)
  const scope = JSON.stringify(sw.entries.get('click'))
  for (const hidden of [message.body, message.title, message.chat_id, message.url]) assert.ok(!scope.includes(hidden))
  await sw.claim()
  await sw.claim()
  const opened = sw.replies.filter(entry => entry.type === 'push.open')
  assert.equal(opened.length, 1)
  assert.deepEqual(opened[0].hint, { binding_id: message.binding_id, kind: 'security', event_id: 7 })
  assert.equal(sw.entries.has('click'), false)
})

test('a click goes only to the selected window, once, before expiry and under the same binding', async () => {
  const sw = worker(first)
  const { options } = await sw.push(message)
  await sw.click(options.data)
  await sw.claim({ ...sw.page, id: 'other' })
  assert.deepEqual(sw.replies, [{ type: 'push.ready' }])
  await sw.claim()
  await sw.claim()
  assert.equal(sw.replies.length, 2)
  assert.deepEqual(sw.replies[1].hint, options.data)
  await sw.click(options.data)
  sw.entries.set('click', { ...sw.entries.get('click') as object, expires: Date.now() - 1 })
  await sw.claim()
  await sw.click(options.data)
  sw.entries.set('owner', { ...first, binding: crypto.randomUUID() })
  await sw.claim()
  assert.equal(sw.replies.filter(r => r.type === 'push.open').length, 1)
})
