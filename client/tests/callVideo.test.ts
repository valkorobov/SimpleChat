import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import type { Chat } from '../src/api/chat.ts'
import { ApiError, type Transport } from '../src/api/transport/http.ts'
import { browserCalls } from '../src/features/calls/browser.ts'
import type { CallAPI, CallState, CallStatus } from '../src/features/calls/model.ts'
import { VoicePeer } from '../src/features/calls/peer.ts'
import { CallVideo, type MediaState } from '../src/features/calls/video.ts'
import { VideoQuality } from '../src/features/calls/videoQuality.ts'

const settle = () => new Promise(resolve => setImmediate(resolve))

function set(t: TestContext, target: object, key: string, value: unknown) {
  const descriptor = Object.getOwnPropertyDescriptor(target, key)
  Object.defineProperty(target, key, { value, configurable: true })
  t.after(() => {
    if (descriptor) Object.defineProperty(target, key, descriptor)
    else Reflect.deleteProperty(target, key)
  })
}

function source(kind = 'video') {
  const track = {
    kind, readyState: 'live',
    stop() { this.readyState = 'ended' },
    getSettings: () => ({ height: 720, width: 1280, facingMode: 'user' }),
  }
  const stream = {
    getTracks: () => [track],
    getVideoTracks: () => kind === 'video' ? [track] : [],
    getAudioTracks: () => kind === 'audio' ? [track] : [],
  } as unknown as MediaStream
  return { track, stream }
}

function client(t: TestContext) {
  const camera = source()
  set(t, globalThis, 'document', new EventTarget())
  set(t, navigator, 'mediaDevices', {
    async getUserMedia(constraints: MediaStreamConstraints) {
      assert.equal(constraints.audio, false)
      return camera.stream
    },
  })
  const attached: (MediaStreamTrack | null)[] = []
  const channel = {
    sender: {
      async replaceTrack(track: MediaStreamTrack | null) { attached.push(track) },
      getParameters: () => ({ encodings: [{}] }), setParameters: async () => {},
    },
    receiver: { track: {} },
  } as unknown as RTCRtpTransceiver
  const pc = { async getStats() { return new Map() } } as unknown as RTCPeerConnection
  const state: Partial<CallStatus> = {}
  const frames: MediaState[] = []
  const video = new CallVideo(() => crypto.randomUUID(), change => Object.assign(state, change))
  t.after(() => video.close())
  function start(generation = 1) {
    video.start(generation, frame => { if (frame.type === 'media') frames.push(frame) })
    video.connected(pc, channel)
  }
  const last = () => frames.at(-1)!
  const remote = (changes: Partial<MediaState>) => video.remoteState({
    type: 'media', generation: last().generation, camera: 'off', request_id: null,
    reply_to: null, receive: false, ...changes,
  })
  return { video, start, last, remote, state, attached, camera }
}

test('camera preview stays private before the answer and before a matching grant in every generation', async t => {
  const { video, start, last, remote, state, attached, camera } = client(t)
  assert.ok(await video.open())
  assert.equal(state.localStream, camera.stream)
  assert.equal(attached.length, 0)
  video.accepted(true, false)
  start()
  const id = last().request_id
  assert.ok(id)
  assert.equal(last().camera, 'requested')
  remote({ reply_to: crypto.randomUUID(), receive: true })
  assert.equal(attached.length, 0)
  remote({ reply_to: id, receive: true })
  await settle()
  assert.equal(last().camera, 'on')
  assert.deepEqual(attached, [camera.track])
  start(2)
  const next = last().request_id
  assert.notEqual(next, id)
  assert.equal(attached.at(-1), null)
  remote({ generation: 1, reply_to: next, receive: true })
  remote({ reply_to: id, receive: true })
  assert.equal(attached.at(-1), null)
  remote({ reply_to: next, receive: true })
  await settle()
  assert.equal(attached.at(-1), camera.track)
  video.hide()
  assert.equal(camera.track.readyState, 'ended')
  assert.equal(last().camera, 'off')
  assert.equal(last().request_id, null)
  assert.equal(attached.at(-1), null)
  remote({ reply_to: next, receive: true })
  assert.equal(attached.at(-1), null)
})

test('an audio answer releases the preview even when the other client has no video capability', async t => {
  const { video, state, camera, attached } = client(t)
  await video.open()
  video.accepted(false, false)
  video.disable()
  assert.equal(camera.track.readyState, 'ended')
  assert.equal(state.localStream, undefined)
  assert.equal(state.videoEnabled, false)
  assert.match(state.videoNotice!, /ответил голосом/)
  assert.equal(attached.length, 0)
})

test('viewing incoming video never requests a camera and consent expires when the source ends', t => {
  const { video, state, start, last, remote, attached } = client(t)
  start()
  const id = crypto.randomUUID()
  remote({ camera: 'requested', request_id: id })
  assert.equal(state.remoteCamera, 'requested')
  assert.equal(last().reply_to, null)
  video.receive(true)
  assert.equal(state.remoteCamera, 'off')
  assert.equal(last().reply_to, id)
  assert.equal(last().receive, true)
  assert.equal(last().camera, 'off')
  remote({ camera: 'on', request_id: id })
  assert.equal(state.remoteCamera, 'on')
  assert.equal(state.remoteStream, undefined)
  start(2)
  remote({ camera: 'requested', request_id: crypto.randomUUID() })
  assert.equal(last().receive, true)
  remote({})
  assert.equal(state.remoteCamera, 'off')
  remote({ camera: 'requested', request_id: crypto.randomUUID() })
  assert.equal(state.remoteCamera, 'requested')
  video.receive(false)
  assert.equal(last().receive, false)
  assert.equal(state.camera, 'off')
  assert.equal(attached.length, 0)
})

test('a remote camera switched off while disconnected requires new consent even within twenty seconds', t => {
  const { video, start, remote, state, last } = client(t)
  start()
  const id = crypto.randomUUID()
  remote({ camera: 'requested', request_id: id })
  video.receive(true)
  remote({ camera: 'on', request_id: id })
  video.suspend()
  start(2)
  remote({})
  remote({ camera: 'requested', request_id: crypto.randomUUID() })
  assert.equal(state.remoteCamera, 'requested')
  assert.equal(last().reply_to, null)
  assert.equal(last().receive, false)
})

test('an explicit video answer allows time for the initial camera permission prompt', t => {
  const { video, start, remote, last } = client(t)
  video.accepted(true, false)
  start()
  remote({})
  const id = crypto.randomUUID()
  remote({ camera: 'requested', request_id: id })
  assert.equal(last().reply_to, id)
  assert.equal(last().receive, true)
})

test('simultaneous camera requests merge, and a decline only stops our local source', async t => {
  const { video, state, start, last, remote, camera, attached } = client(t)
  start()
  const id = crypto.randomUUID()
  remote({ camera: 'requested', request_id: id })
  await video.open()
  assert.equal(last().reply_to, id)
  assert.equal(last().receive, true)
  remote({ camera: 'on', request_id: id, reply_to: last().request_id, receive: false })
  assert.equal(camera.track.readyState, 'ended')
  assert.equal(last().receive, true)
  assert.equal(state.remoteCamera, 'on')
  assert.equal(state.camera, 'off')
  assert.equal(attached.length, 0)
})

test('switching cameras replaces the source without another video request or a microphone prompt', async t => {
  const { video, state, start, last, remote, camera, attached } = client(t)
  const back = source()
  set(t, camera.track, 'getSettings', () => ({ deviceId: 'front', facingMode: 'user' }))
  set(t, back.track, 'getSettings', () => ({ deviceId: 'back', facingMode: 'environment' }))
  set(t, navigator.mediaDevices, 'enumerateDevices', async () => [
    { kind: 'videoinput', deviceId: 'front' }, { kind: 'videoinput', deviceId: 'back' },
  ])
  start()
  await video.open()
  const request = last().request_id
  remote({ reply_to: request, receive: true })
  await settle()
  assert.equal(state.front, true)
  set(t, navigator.mediaDevices, 'getUserMedia', async (options: MediaStreamConstraints) => {
    assert.equal(options.audio, false)
    assert.deepEqual((options.video as MediaTrackConstraints).deviceId, { exact: 'back' })
    return back.stream
  })
  assert.ok(await video.open(true))
  await settle()
  assert.equal(camera.track.readyState, 'ended')
  assert.equal(state.front, false)
  assert.equal(state.localStream, back.stream)
  assert.deepEqual(attached, [camera.track, back.track])
  assert.equal(last().request_id, request)
  assert.equal(last().camera, 'on')
})

test('request timeout cannot be bypassed by a late grant', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const { video, start, last, remote, camera, attached } = client(t)
  start()
  await video.open()
  const request = last().request_id
  t.mock.timers.tick(20_001)
  assert.equal(camera.track.readyState, 'ended')
  assert.equal(last().camera, 'off')
  remote({ reply_to: request, receive: true })
  assert.equal(attached.length, 0)
})

test('a late camera permission after hangup stops the new track immediately', async t => {
  const { video, start, state, camera, attached } = client(t)
  const access = Promise.withResolvers<MediaStream>()
  set(t, navigator.mediaDevices, 'getUserMedia', () => access.promise)
  start()
  const opening = video.open()
  video.close()
  access.resolve(camera.stream)
  assert.equal(await opening, false)
  assert.equal(camera.track.readyState, 'ended')
  assert.equal(state.localStream, undefined)
  assert.equal(attached.length, 0)
})

test('hiding a tab while granting camera access cancels the invitation even if it is visible again', async t => {
  const camera = source()
  const mic = source('audio')
  const page = Object.assign(new EventTarget(), { hidden: false })
  const access = Promise.withResolvers<MediaStream>()
  set(t, globalThis, 'document', page)
  set(t, globalThis, 'window', Object.assign(new EventTarget(), {
    RTCPeerConnection: class { addTransceiver() {} },
  }))
  set(t, navigator, 'mediaDevices', {
    async getUserMedia(options: MediaStreamConstraints) { return options.audio ? mic.stream : access.promise },
  })
  let requests = 0
  const transport = {
    current: () => null,
    async request() { requests++ },
  } as unknown as Transport
  const calls = browserCalls(transport, 'session', () => crypto.randomUUID(), () => {})
  const stop = calls.start()
  calls.dial({ kind: 'direct', chat_id: 'pair', last_event_seq: '1', title: 'Кирилл' } as Chat, true)
  await settle()
  page.hidden = true
  page.dispatchEvent(new Event('visibilitychange'))
  page.hidden = false
  page.dispatchEvent(new Event('visibilitychange'))
  access.resolve(camera.stream)
  await settle()
  stop()
  assert.equal(requests, 0)
  assert.equal(camera.track.readyState, 'ended')
  assert.equal(mic.track.readyState, 'ended')
})

test('an unavailable video pilot offers voice and only dials again after the user confirms', async t => {
  let stop: () => void
  t.after(() => stop?.())
  const camera = source()
  set(t, globalThis, 'document', new EventTarget())
  set(t, globalThis, 'window', Object.assign(new EventTarget(), {
    RTCPeerConnection: class { addTransceiver() {} },
  }))
  const mic = source('audio')
  set(t, navigator, 'mediaDevices', {
    async getUserMedia(options: MediaStreamConstraints) { return options.audio ? mic.stream : camera.stream },
  })
  const requests: string[] = []
  const transport = {
    async request(path: string, options: { body?: { requested_media?: string } }) {
      if (path === '/calls') {
        requests.push(options.body?.requested_media ?? 'audio')
        throw new ApiError(403, 'call_unavailable')
      }
      return { enabled: true, call: null }
    },
  } as Transport
  let state: CallState = {}
  const calls = browserCalls(transport, 'session', () => crypto.randomUUID(), next => { state = next })
  stop = calls.start()
  calls.dial({ kind: 'direct', chat_id: 'pair', last_event_seq: '1', title: 'Кирилл' } as Chat, true)
  await settle()
  assert.equal(state.call?.audioFallback, true)
  assert.deepEqual(requests, ['video'])
  assert.equal(camera.track.readyState, 'ended')
  assert.equal(mic.track.readyState, 'ended')
  calls.audioOnly!()
  await settle()
  assert.deepEqual(requests, ['video', 'audio'])
})

test('a pending voice fallback never hides a new incoming invitation', async t => {
  set(t, globalThis, 'document', new EventTarget())
  set(t, globalThis, 'window', Object.assign(new EventTarget(), { RTCPeerConnection: class {} }))
  set(t, navigator, 'mediaDevices', { getUserMedia: () => assert.fail('Unexpected permission prompt') })
  const transport = {
    async request(path: string) {
      assert.equal(path, '/calls/current')
      return { enabled: true, call: {
        direction: 'incoming', state: 'ringing', peer_name: 'Мария', muted: true, call_id: 'incoming',
        expires_at: new Date(Date.now() + 30_000).toISOString(),
      } }
    },
  } as Transport
  let state: CallState = {}
  const calls = browserCalls(transport, 'session', () => crypto.randomUUID(), next => { state = next })
  const stop = calls.start()
  try {
    calls.dial({ kind: 'direct', chat_id: 'pair', last_event_seq: '1', title: 'Кирилл' } as Chat, true)
    assert.equal(state.call?.audioFallback, true)
    await settle()
    assert.equal(state.call?.phase, 'incoming')
    assert.equal(state.call?.audioFallback, undefined)
    calls.audioOnly!()
    assert.equal(state.call?.title, 'Мария')
  } finally { stop() }
})

test('quality lowers gradually, pauses only video, and resumes using live audio feedback', () => {
  const quality = new VideoQuality()
  const stats = (loss: number, route = 'host') => new Map([
    ['t', { type: 'transport', selectedCandidatePairId: 'p' }],
    ['p', { localCandidateId: 'c', currentRoundTripTime: .05 }],
    ['c', { candidateType: route }],
    ['video', { type: 'remote-inbound-rtp', kind: 'video', fractionLost: loss }],
    ['audio', { type: 'remote-inbound-rtp', kind: 'audio', fractionLost: 0 }],
  ]) as RTCStatsReport
  const resolution = () => quality.limit.height
  for (const height of [2160, 1440, 1080, 720, 480, 360]) {
    assert.equal(quality.limit.height, height)
    assert.equal(quality.sample(stats(.10)), false)
    assert.equal(quality.sample(stats(.10)), false)
    assert.equal(quality.sample(stats(.10)), true)
  }
  assert.ok(quality.paused)
  for (let i = 0; i < 5; i++) quality.sample(stats(.10))
  assert.equal(resolution(), 360)
  for (const height of [480, 720, 1080, 1440, 2160]) {
    for (let i = 0; i < 5; i++) quality.sample(stats(0, 'relay'))
    assert.equal(resolution(), height)
  }
})

test('ICE restart reuses the open socket and refreshes only aging TURN credentials before the offer', async t => {
  let now = 0
  t.mock.method(Date, 'now', () => now)
  const requests: string[] = []
  let socket: WebSocket
  set(t, globalThis, 'location', { origin: 'https://chat.test' })
  set(t, globalThis, 'Audio', class { pause() {} })
  set(t, globalThis, 'WebSocket', class {
    static OPEN = 1
    readyState = 1
    constructor() { socket = this as unknown as WebSocket; requests.push('socket') }
    send() {}
    close() {}
  })
  set(t, globalThis, 'RTCPeerConnection', class {
    signalingState = 'stable'
    addTrack() {}
    async createOffer() { requests.push('offer'); return { sdp: 'test' } }
    async setLocalDescription() {}
    setConfiguration() { requests.push('configure') }
    close() {}
  })
  let turn = true
  const api = {
    async ticket() {
      requests.push('ticket')
      return { ice_servers: [{ urls: [turn ? 'turns:relay.test' : 'stun:relay.test'] }] }
    },
  } as unknown as CallAPI
  const peer = new VoicePeer(api, 'id', true, source('audio').stream, {
    ended: () => assert.fail('Unexpected hangup'), status: () => {}, playback: () => {},
  })
  async function restart(generation: number) {
    socket.onmessage!(new MessageEvent('message', { data: JSON.stringify({ type: 'start', generation }) }))
    await settle()
  }
  try {
    peer.start()
    await settle()
    await restart(1)
    now += 49 * 60_000
    await restart(2)
    assert.deepEqual(requests, ['ticket', 'socket', 'offer', 'offer'])
    turn = false
    now += 12 * 60_000
    await restart(3)
    now += 61 * 60_000
    await restart(4)
    assert.deepEqual(requests, ['ticket', 'socket', 'offer', 'offer', 'ticket', 'configure', 'offer', 'offer'])
  } finally { peer.close() }
})
