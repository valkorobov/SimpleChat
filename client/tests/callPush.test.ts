import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { ApiError, type RequestOptions, type Transport } from '../src/api/transport/http.ts'
import { browserCalls } from '../src/features/calls/browser.ts'
import { callInvitations, type CallNotice } from '../src/features/calls/invitation.ts'
import type { Call, CallState } from '../src/features/calls/model.ts'
import { closeInvitation, receivesCalls, ring } from '../src/features/calls/ringing.ts'
import { decodeCallPush, decodePush } from '../src/sync/push.ts'

const settle = () => new Promise(resolve => setImmediate(resolve))
const enabled = {
  session: 'session', binding: crypto.randomUUID(), revision: 'r1', action: 'action', callsAvailable: true,
  events: { message: false, membership: false, security: false, incoming_call: true },
}

function property(t: TestContext, target: object, key: string, value: unknown) {
  const old = Object.getOwnPropertyDescriptor(target, key)
  Object.defineProperty(target, key, { configurable: true, value })
  t.after(() => {
    if (old) Object.defineProperty(target, key, old)
    else Reflect.deleteProperty(target, key)
  })
}

function tab(t: TestContext) {
  let stop: () => void
  t.after(() => { clicks.dismiss(); stop() })
  const invitation: Call = {
    call_id: crypto.randomUUID(), chat_id: 'pair', direction: 'incoming', muted: false, peer_name: 'Анна',
    state: 'ringing', selected: false, requested_media: 'video', answered_media: 'audio',
    expires_at: new Date(Date.now() + 15_000).toISOString(),
  }
  const page = Object.assign(new EventTarget(), {
    hidden: false, visibilityState: 'visible', hasFocus: (): boolean => true,
  })
  property(t, globalThis, 'document', page)
  property(t, globalThis, 'window', Object.assign(new EventTarget(), {
    RTCPeerConnection: class { addTransceiver() {} },
  }))
  const mic = t.mock.fn(async (): Promise<MediaStream> => { throw Error('Unexpected microphone request') })
  property(t, navigator, 'mediaDevices', { getUserMedia: mic })
  const requests: { path: string; options: RequestOptions }[] = []
  const server = {
    current: invitation as Call | null,
    lookup: async (): Promise<Call | null> => invitation,
  }
  const transport = {
    current: () => null,
    async request(path: string, options: RequestOptions) {
      requests.push({ path, options })
      if (path.endsWith('/presented')) return
      return { enabled: true, call: path === '/calls/current' ? server.current : await server.lookup() }
    },
  } as unknown as Transport
  let state: CallState = {}
  let notice: CallNotice | undefined
  const actions = browserCalls(transport, 'session', () => 'tab', next => { state = next })
  stop = actions.start()
  const clicks = callInvitations(next => { notice = next })
  const click = {
    callId: invitation.call_id, signal: new AbortController().signal, expires: Date.parse(invitation.expires_at),
    verify: async () => true, valid: async () => true,
  }
  return { invitation, page, server, actions, clicks, click, requests, mic, state: () => state, notice: () => notice }
}

test('a web call hint is an expiring read only, outside native push navigation', () => {
  const hint = {
    kind: 'incoming_call', binding_id: enabled.binding, revision: 'r1', call_id: crypto.randomUUID(),
    expires_at: '2026-03-10T09:10:00.123456+00:00', peer_name: 'Анна', command: 'accept', url: '/chats',
  }
  assert.equal(decodePush(hint), null)
  assert.deepEqual(decodeCallPush(hint), {
    kind: 'incoming_call', binding: enabled.binding, revision: 'r1', callId: hint.call_id,
    expires: Date.parse(hint.expires_at),
  })
  for (const change of [{ call_id: 'current' }, { binding_id: '' }, { revision: '' }, { expires_at: 20 },
    { expires_at: '2026-03-10T09:10:00' }, { expires_at: '2026-03-10T09:10:00+02:00' }]) {
    assert.equal(decodeCallPush({ ...hint, ...change }), null)
  }
})

test('cold handoff waits for ready.calls and a fresh snapshot without media or session activity', async t => {
  const { clicks, click, actions, requests, state, mic } = tab(t)
  clicks.open(click)
  await settle()
  assert.equal(requests.length, 0)
  clicks.ready(actions)
  await settle()
  assert.equal(requests[0].path, '/calls/' + click.callId)
  assert.equal(requests[0].options.sessionId, 'session')
  assert.deepEqual(requests[0].options.headers, { 'X-Call-Endpoint': 'tab' })
  assert.equal(requests[0].options.activity, undefined)
  assert.equal(state().call?.phase, 'incoming')
  assert.equal(state().call?.requestedVideo, true)
  assert.equal(mic.mock.callCount(), 0)
  assert.ok(requests.every(({ options }) => !options.method))
})

test('expired or cancelled handoffs never initiate a scoped read after readiness', async t => {
  t.mock.timers.enable({ apis: ['Date', 'setTimeout'], now: Date.now() })
  const { clicks, click, notice, actions, requests } = tab(t)
  clicks.open({ ...click, expires: Date.now() - 1, verify: async () => false })
  await settle()
  assert.equal(notice(), undefined)
  clicks.open({ ...click, expires: Date.now() - 1 })
  await settle()
  assert.equal(notice()?.message, 'Вызов уже недоступен')
  clicks.open(click)
  await settle()
  t.mock.timers.tick(15_000)
  assert.equal(notice()?.message, 'Вызов уже недоступен')
  const abort = new AbortController()
  clicks.open({ ...click, expires: Date.now() + 5000, signal: abort.signal })
  await settle()
  abort.abort()
  clicks.ready(actions)
  await settle()
  assert.equal(notice(), undefined)
  assert.equal(requests.length, 0)
})

test('a newer click or local opt-out invalidates even a completed scoped response', async t => {
  const { clicks, click, actions, server, invitation, state, notice } = tab(t)
  clicks.ready(actions)
  const result = Promise.withResolvers<Call>()
  server.lookup = () => result.promise
  clicks.open(click)
  await settle()
  clicks.open({ ...click, callId: crypto.randomUUID(), verify: async () => false })
  result.resolve(invitation)
  await settle()
  assert.equal(state().call, undefined)
  clicks.open({ ...click, valid: async () => false })
  await settle()
  assert.equal(state().call, undefined)
  assert.equal(notice(), undefined)
})

test('a delayed empty read for A cannot displace an incoming B or issue a command', async t => {
  const { clicks, click, actions, invitation, requests, server, state } = tab(t)
  clicks.ready(actions)
  const result = Promise.withResolvers<null>()
  server.lookup = () => result.promise
  clicks.open(click)
  await settle()
  server.current = { ...invitation, call_id: crypto.randomUUID() }
  actions.refresh()
  await settle()
  result.resolve(null)
  await settle()
  assert.equal(state().call?.callId, server.current.call_id)
  assert.ok(requests.every(({ options }) => !options.method))
})

test('an invalid or muted invitation is unavailable, including a retry after network loss', async t => {
  const { clicks, click, actions, invitation, server, state, notice, mic } = tab(t)
  clicks.ready(actions)
  for (const change of [
    { call_id: crypto.randomUUID() }, { muted: true }, { state: 'accepted' as const },
    { direction: 'outgoing' as const }, { expires_at: new Date(Date.now() - 1).toISOString() },
  ]) {
    server.lookup = async () => { throw new ApiError(0, 'network_error') }
    clicks.open(click)
    await settle()
    const retry = notice()?.retry
    assert.ok(retry)
    server.lookup = async () => ({ ...invitation, ...change })
    retry()
    await settle()
    assert.equal(notice()?.message, 'Вызов уже недоступен')
    assert.equal(state().call, undefined)
  }
  assert.equal(mic.mock.callCount(), 0)
})

test('the original server deadline stops ringing, rechecks and never sends decline', async t => {
  t.mock.timers.enable({ apis: ['Date', 'setTimeout', 'setInterval'], now: Date.now() })
  const { actions, invitation, state, requests, mic } = tab(t)
  invitation.expires_at = new Date(Date.now() + 800).toISOString()
  actions.refresh()
  await settle()
  t.mock.timers.tick(799)
  assert.equal(state().call?.phase, 'incoming')
  t.mock.timers.tick(1)
  await settle()
  actions.answer()
  assert.equal(state().call, undefined)
  assert.equal(mic.mock.callCount(), 0)
  assert.deepEqual(requests.map(r => r.path), ['/calls/current', '/calls/current'])
})

test('granting microphone access after the deadline releases it without accepting or declining', async t => {
  t.mock.timers.enable({ apis: ['Date', 'setTimeout', 'setInterval'], now: Date.now() })
  const { actions, invitation, requests, mic } = tab(t)
  const grant = Promise.withResolvers<MediaStream>()
  const stop = t.mock.fn()
  mic.mock.mockImplementation(() => grant.promise)
  invitation.expires_at = new Date(Date.now() + 500).toISOString()
  actions.refresh()
  await settle()
  actions.answer()
  assert.equal(mic.mock.callCount(), 1)
  t.mock.timers.tick(500)
  grant.resolve({ getTracks: () => [{ stop }] } as unknown as MediaStream)
  await settle()
  assert.equal(stop.mock.callCount(), 1)
  assert.deepEqual(requests.map(r => r.path), ['/calls/current', '/calls/current'])
})

test('only the current eligible binding suppresses sound and cleanup targets one invitation', () => {
  assert.ok(receivesCalls(enabled, enabled.session))
  assert.equal(receivesCalls(enabled, 'other'), false)
  for (const change of [{ manual: true }, { suspended: true }, { pending: 'off' as const }, { callsAvailable: false },
    { binding: undefined }, { events: undefined }, { events: { ...enabled.events, incoming_call: false } }]) {
    assert.equal(receivesCalls({ ...enabled, ...change }, enabled.session), false)
  }
  const data = { kind: 'incoming_call', binding_id: enabled.binding, call_id: 'a' }
  const closed: number[] = []
  const notifications = [data, { ...data, call_id: 'b' }, { ...data, kind: 'message' }, { ...data, binding_id: 'old' }]
    .map((data, i) => ({ data, close: () => { closed.push(i) } }) as Notification)
  closeInvitation(notifications, enabled.binding, 'a')
  assert.deepEqual(closed, [0])
})

function installPush(t: TestContext) {
  const binding = { ...enabled }
  property(t, globalThis, 'Notification', { permission: 'granted' })
  property(t, globalThis, 'indexedDB', { open() {
    const owner = { result: binding, onsuccess() {} }
    const tx = { objectStore: () => ({ get: () => owner }), oncomplete() {} }
    const open = { result: {
      objectStoreNames: { contains: () => true }, transaction: () => tx, close() {},
    }, onsuccess() {} }
    queueMicrotask(() => { open.onsuccess(); owner.onsuccess(); tx.oncomplete() })
    return open
  } })
  return binding
}

test('only a focused, mounted invitation with call push sends one passive acknowledgement', async t => {
  const { actions, page, requests, invitation } = tab(t)
  installPush(t)
  actions.refresh()
  await settle()
  const present = () => actions.presented!(invitation.call_id)
  page.visibilityState = 'hidden'
  present()
  page.visibilityState = 'visible'
  page.hasFocus = () => false
  present()
  page.hasFocus = () => true
  present()
  page.hasFocus = () => false
  await settle()
  assert.equal(requests.length, 1)
  page.hasFocus = () => true
  present()
  present()
  await settle()
  assert.equal(requests.length, 2)
  assert.deepEqual(requests[1], { path: '/calls/' + invitation.call_id + '/presented',
    options: { method: 'POST', sessionId: 'session', headers: { 'X-Call-Endpoint': 'tab' } } })
})

function installSound(t: TestContext) {
  const count = { created: 0, closed: 0 }
  class Sound {
    constructor() { ++count.created }
    async resume() {}
    async close() { ++count.closed }
  }
  if (typeof window === 'undefined') property(t, globalThis, 'window', {})
  property(t, window, 'AudioContext', Sound)
  property(t, globalThis, 'AudioContext', Sound)
  return count
}

test('a hidden tab stays quiet with call push but resumes ringing after a pilot rollback', async t => {
  const { actions, page } = tab(t)
  const owner = installPush(t)
  const count = installSound(t)
  page.hidden = true
  actions.refresh()
  await settle()
  assert.equal(count.created, 0)
  owner.callsAvailable = false
  actions.refresh()
  await settle()
  assert.equal(count.created, 1)
  owner.callsAvailable = true
  actions.refresh()
  await settle()
  assert.equal(count.closed, 1)
  page.hidden = false
  document.dispatchEvent(new Event('visibilitychange'))
  await settle()
  assert.equal(count.created, 2)
})

test('two tabs share one audible context and the waiting one can take over', async t => {
  const count = installSound(t)
  const first = ring(Date.now() + 10_000)!
  const second = ring(Date.now() + 10_000)!
  try {
    await settle()
    assert.equal(count.created, 1)
    first()
    await settle()
    assert.equal(count.closed, 1)
    assert.equal(count.created, 2)
  } finally { first(); second() }
  await settle()
  assert.equal(count.closed, 2)
})
