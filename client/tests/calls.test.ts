import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import type { Chat } from '../src/api/chat.ts'
import { ApiError, type RequestOptions, type Transport } from '../src/api/transport/http.ts'
import { browserCalls } from '../src/features/calls/browser.ts'
import { CallAPI, callable, duration, type Call, type CallState } from '../src/features/calls/model.ts'
import { selectedRoute } from '../src/features/calls/peer.ts'
import { nativeSession } from '../src/platform/nativeSession.ts'

const chat = {
  chat_id: 'pair', membership_id: 'member', kind: 'direct', title: 'Алиса', last_event_seq: '1',
} as Chat

const invitation: Call = {
  requested_media: 'audio', answered_media: 'audio',
  call_id: 'call', chat_id: 'pair', direction: 'incoming', muted: true,
  peer_name: chat.title, selected: false, state: 'ringing', expires_at: new Date(Date.now() + 30_000).toISOString(),
}

test('dial is offered only after sending the first message in an accessible personal chat', () => {
  assert.ok(callable(chat))
  assert.ok(!callable({ ...chat, last_event_seq: '0' }))
  assert.ok(!callable({ ...chat, blocked: true }))
  assert.ok(!callable({ ...chat, hidden: true }))
  assert.ok(!callable({ ...chat, kind: 'group' }))
  assert.equal(duration(-1), '00:00')
  assert.equal(duration(90.8), '01:30')
})

test('advertise video for upgrades, request and answer with video only on explicit actions', async () => {
  const sent: RequestOptions[] = []
  const api = new CallAPI({
    async request<T>(_path: string, options: RequestOptions = {}) {
      sent.push(options)
      return { enabled: true, call: invitation } as T
    },
  }, 'session', () => 'tab', () => 'id')
  await api.dial(chat)
  await api.dial(chat, true)
  await api.act('call', 'accept')
  await api.act('call', 'accept', true)
  await api.act('call', 'decline')
  const dial = { request_id: 'id', endpoint_id: 'tab', chat_id: 'pair', membership_id: 'member' }
  assert.deepEqual(sent[0].body, dial)
  assert.deepEqual(sent[1].body, { ...dial, requested_media: 'video' })
  for (const command of sent.slice(0, 3)) assert.deepEqual(command.headers, { 'X-Call-Video': '1' })
  assert.deepEqual(sent[3].headers, { 'X-Call-Video': '1', 'X-Call-Answer': 'video' })
  assert.deepEqual(sent[4].headers, {})
})

test('lost command response reuses the same request and tab, with no tab secret in URLs', async () => {
  const requests: { path: string; options: RequestOptions }[] = []
  const transport = {
    async request<T>(path: string, options: RequestOptions = {}) {
      requests.push({ path, options })
      if (requests.length === 2) throw new ApiError(0, 'network_error')
      return { enabled: true, call: invitation } as T
    },
  }
  let ids = 0
  const calls = new CallAPI(transport, 'session', () => 'secret', () => String(++ids))
  await calls.current(new AbortController().signal)
  await calls.act(invitation.call_id, 'accept')
  assert.deepEqual(requests.map(r => r.path), ['/calls/current', '/calls/call/accept', '/calls/call/accept'])
  assert.deepEqual(requests[0].options.headers, { 'X-Call-Endpoint': 'secret' })
  assert.equal(ids, 1)
  assert.deepEqual(requests[1], requests[2])
  assert.deepEqual(requests[1].options.body, { request_id: '1', endpoint_id: 'secret' })
  assert.ok(requests.every(r => r.options.sessionId === 'session'))
})

test('a server without APNs can still register the device for foreground calls', async () => {
  const sent: RequestOptions[] = []
  const calls = new CallAPI({
    async request<T>(path: string, options: RequestOptions = {}) {
      assert.equal(path, '/notifications/voip-device')
      sent.push(options)
      if (sent.length === 1) throw new ApiError(503, 'push_unavailable')
      return undefined as T
    },
  }, 'session', () => '', () => '')
  const registration = { device_secret: 'key', token: 'push' }
  assert.equal(await calls.register(registration), 'foreground')
  assert.deepEqual(sent, [
    { method: 'PUT', sessionId: 'session', body: registration },
    { method: 'PUT', sessionId: 'session', body: { device_secret: 'key', token: null } },
  ])
  assert.equal(await calls.register({ ...registration, token: null }), 'foreground')
  assert.equal(await calls.register(registration), 'enabled')
  assert.equal(await calls.register({ device_secret: 'key' }), 'foreground')
  assert.deepEqual(JSON.parse(JSON.stringify(sent.at(-1)?.body)), { device_secret: 'key' })
})

test('a network failure while registering VoIP must not silently erase the current token', async () => {
  let attempts = 0
  const calls = new CallAPI({
    async request() { ++attempts; throw new ApiError(0, 'network_error') },
  }, 'session', () => '', () => '')
  await assert.rejects(() => calls.register({ device_secret: 'key', token: 'push' }), { code: 'network_error' })
  assert.equal(attempts, 1)
})

test('route metrics use the selected pair only, and never expose the candidate addresses', () => {
  const rows = new Map<string, object>([
    ['transport', { type: 'transport', selectedCandidatePairId: 'selected' }],
    ['selected', { localCandidateId: 'a', remoteCandidateId: 'b' }],
    ['unused', { candidateType: 'relay' }],
    ['a', { candidateType: 'host', address: '127.0.0.1' }],
  ])
  const route = () => selectedRoute(rows as RTCStatsReport)
  assert.equal(route(), 'unknown')
  rows.set('b', { candidateType: 'srflx' })
  assert.equal(route(), 'direct')
  rows.set('b', { candidateType: 'relay' })
  assert.equal(route(), 'relay')
  rows.set('a', { candidateType: 'relay' })
  assert.equal(route(), 'relay')
})

test('forgetting an offline iOS session attempts to clear both keys even when one fails', async () => {
  let cleared = false
  let persisted = false
  const { credentials } = nativeSession('https://chat.test', {
    load: async () => null,
    save: async () => { persisted = true },
    clearPreviews() { throw Error('unavailable') },
    clearCalls() { cleared = true },
  })
  await assert.rejects(() => credentials.write(null, { localOnly: true }), { code: 'secure_storage_failed' })
  assert.equal(cleared, true)
  assert.equal(persisted, false)
})

function browser(t: TestContext) {
  const restore: (() => void)[] = []
  function property(target: object, key: string, value: unknown) {
    const old = Object.getOwnPropertyDescriptor(target, key)
    Object.defineProperty(target, key, { configurable: true, value })
    restore.push(() => {
      if (old) Object.defineProperty(target, key, old)
      else Reflect.deleteProperty(target, key)
    })
  }
  const access = Promise.withResolvers<MediaStream>()
  let stopped = 0
  let asking = 0
  const done = () => new Promise(resolve => setImmediate(resolve))
  property(globalThis, 'window', Object.assign(new EventTarget(), { RTCPeerConnection: class {} }))
  property(globalThis, 'document', new EventTarget())
  property(navigator, 'mediaDevices', {
    getUserMedia() { ++asking; return access.promise },
  })
  const paths: string[] = []
  let current: Call | null = invitation
  const transport = {
    async request(path: string) {
      paths.push(path)
      if (path === '/calls') throw new ApiError(409, 'call_busy')
      return { enabled: true, call: current }
    },
  } as Transport
  let state: CallState = {}
  const actions = browserCalls(transport, 'session', () => 'uuid', next => { state = next })
  const stop = actions.start()
  t.after(() => { stop(); restore.forEach(job => job()) })
  return {
    actions, paths, done,
    state: () => state, asking: () => asking, stopped: () => stopped,
    remoteCancel: () => { current = null; actions.refresh() },
    allow: () => access.resolve({
      getTracks: () => [{ stop: () => ++stopped }], getAudioTracks: () => [{}],
    } as unknown as MediaStream),
  }
}

test('a late mic grant cannot claim an invitation answered on another tab', async t => {
  const tab = browser(t)
  tab.actions.refresh()
  await tab.done()
  assert.equal(tab.state().call?.phase, 'incoming')
  assert.equal(tab.asking(), 0)
  tab.actions.answer()
  assert.equal(tab.asking(), 1)
  tab.remoteCancel()
  await tab.done()
  tab.allow()
  await tab.done()
  assert.equal(tab.state().call, undefined)
  assert.deepEqual(tab.paths, ['/calls/current', '/calls/current'])
  assert.equal(tab.stopped(), 1)
})

test('cancellation while waiting for microphone does not start an outgoing call', async t => {
  const tab = browser(t)
  tab.actions.dial(chat)
  assert.equal(tab.asking(), 1)
  tab.actions.end()
  tab.allow()
  await tab.done()
  assert.equal(tab.state().call, undefined)
  assert.deepEqual(tab.paths, [])
  assert.equal(tab.stopped(), 1)
})

test('closing a tab while the microphone prompt is open leaves the other devices ringing', async t => {
  const tab = browser(t)
  tab.actions.refresh()
  await tab.done()
  tab.actions.answer()
  window.dispatchEvent(new Event('pagehide'))
  tab.allow()
  await tab.done()
  assert.equal(tab.state().call, undefined)
  assert.deepEqual(tab.paths, ['/calls/current'])
  assert.equal(tab.stopped(), 1)
})

test('a simultaneous incoming call is offered again, never answered automatically', async t => {
  const tab = browser(t)
  tab.actions.dial(chat)
  tab.actions.refresh()
  tab.allow()
  await tab.done()
  assert.equal(tab.state().call?.phase, 'incoming')
  assert.deepEqual(tab.paths, ['/calls', '/calls/current'])
  assert.equal(tab.stopped(), 1)
})
