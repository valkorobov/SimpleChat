import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test, type TestContext } from 'node:test'
import { validMediaV2, type MediaV2 } from '../src/features/calls/media.ts'
import type { CallStatus, CallAPI } from '../src/features/calls/model.ts'
import { VoicePeer } from '../src/features/calls/peer.ts'
import { Statistics } from '../src/features/calls/statistics.ts'
import { mobileAvailable, saving } from '../src/features/calls/traffic.ts'
import { CallVideo } from '../src/features/calls/video.ts'
import { VideoQuality } from '../src/features/calls/videoQuality.ts'

const settle = () => new Promise(resolve => setImmediate(resolve))

function stub(t: TestContext, target: object, key: string, value: unknown) {
  const descriptor = Object.getOwnPropertyDescriptor(target, key)
  Object.defineProperty(target, key, { value, configurable: true })
  t.after(() => {
    if (descriptor) Object.defineProperty(target, key, descriptor)
    else Reflect.deleteProperty(target, key)
  })
}

function capture() {
  const track = {
    kind: 'video', readyState: 'live', onended: null as (() => void) | null,
    getSettings: () => ({ height: 1280, width: 720 }),
    stop() { this.readyState = 'ended' },
  }
  const stream = {
    getVideoTracks: () => [track], getAudioTracks: () => [], getTracks: () => [track],
  } as unknown as MediaStream
  return { stream, track }
}

function call(t: TestContext, caller = false) {
  stub(t, globalThis, 'document', { hidden: false })
  stub(t, globalThis, 'window', {})
  const camera = capture()
  const screen = capture()
  let picks = 0
  stub(t, navigator, 'mediaDevices', {
    getUserMedia: async () => camera.stream,
    getDisplayMedia: async (constraints: DisplayMediaStreamOptions) => {
      assert.equal(constraints.audio, false)
      picks++
      return screen.stream
    },
  })
  const attached: (MediaStreamTrack | null)[] = []
  const channel = {
    sender: {
      track: null as MediaStreamTrack | null,
      async replaceTrack(track: MediaStreamTrack | null) { attached.push(track); this.track = track },
      getParameters: () => ({ encodings: [{}] }), setParameters: async () => {},
    },
    receiver: { track: {} },
  } as unknown as RTCRtpTransceiver
  const state: Partial<CallStatus> = {}
  const frames: MediaV2[] = []
  const video = new CallVideo(() => crypto.randomUUID(), patch => Object.assign(state, patch))
  const start = (generation = 1) => {
    video.start(generation, frame => {
      if (frame.type === 'media_v2') {
        assert.ok(validMediaV2(frame))
        frames.push(frame)
      }
    }, true, caller)
    video.connected({} as RTCPeerConnection, channel)
  }
  const last = () => frames.at(-1)!
  const remote = (changes: Partial<MediaV2>) => video.remoteState({
    type: 'media_v2', source: 'none', state: 'off', request_id: null, reply_to: null,
    receive: false, receive_limit: 'auto', generation: last().generation, ...changes,
  })
  start()
  t.after(() => video.close())
  return { video, last, start, remote, camera, screen, channel, state, attached, picks: () => picks }
}

test('the client validates the same v2 snapshots as Realtime and Swift', () => {
  const examples = JSON.parse(readFileSync(new URL('../../contracts/call-media-v2.json', import.meta.url), 'utf8'))
  for (const value of examples.valid) assert.ok(validMediaV2(value))
  for (const value of examples.invalid) assert.equal(validMediaV2(value), false)
})

test('camera consent never attaches the display, and withdrawing stops capture without resuming the camera', async t => {
  const { video, last, remote, state, camera, screen, attached, picks } = call(t)
  await video.open()
  const original = last().request_id
  remote({ reply_to: original, receive: true })
  await settle()
  assert.equal(last().state, 'on')
  video.share()
  const id = last().request_id
  assert.ok(id && id !== original)
  assert.equal(camera.track.readyState, 'ended')
  assert.equal(attached.at(-1), null)
  remote({ reply_to: original, receive: true })
  remote({ receive_limit: '360p' })
  video.share()
  assert.equal(picks(), 0)
  assert.equal(state.screenReady, false)
  assert.match(state.qualityReason!, /360p/)
  remote({ reply_to: id.toUpperCase(), receive: true })
  assert.equal(picks(), 0)
  assert.equal(state.screenReady, true)
  video.share()
  await settle()
  assert.equal(picks(), 1)
  assert.equal(last().state, 'on')
  assert.equal(attached.at(-1), screen.track)
  remote({ reply_to: id, receive: false })
  assert.equal(last().source, 'none')
  assert.equal(screen.track.readyState, 'ended')
  assert.equal(state.localStream, undefined)
  assert.equal(attached.at(-1), null)
})

test('display consent cannot be inherited, replayed or obtained through simultaneous cameras', async t => {
  const { video, last, remote, state } = call(t)
  video.accepted(true, false)
  await video.open()
  const request = crypto.randomUUID().toUpperCase()
  const screen = { source: 'screen', state: 'requested', request_id: request } as const
  remote(screen)
  assert.equal(state.remoteCamera, 'requested')
  assert.equal(last().receive, false)
  video.receive(true)
  assert.equal(last().reply_to, request)
  remote({ ...screen, state: 'on', source: 'camera' })
  assert.equal(state.remoteSource, 'screen')
  assert.equal(state.remoteCamera, 'off')
  remote({ ...screen, state: 'on' })
  assert.equal(state.remoteCamera, 'on')
  video.receive(false)
  assert.equal(last().receive, false)
  assert.equal(last().reply_to, request)
  assert.equal(state.remoteCamera, 'off')
  remote({})
  remote({ ...screen, request_id: request.toLowerCase() })
  assert.equal(state.remoteSource, 'none')
  assert.equal(last().reply_to, null)
})

test('a late button press cannot accept a newer request for a different source or generation', t => {
  const { video, state, remote, last, start } = call(t)
  const id = crypto.randomUUID()
  remote({ source: 'camera', state: 'requested', request_id: id })
  const camera = state.remoteRequest!
  const screen = { source: 'screen', state: 'requested', request_id: crypto.randomUUID() } as const
  remote(screen)
  video.receive(true, camera)
  assert.equal(last().receive, false)
  const old = state.remoteRequest!
  start(2)
  remote(screen)
  video.receive(true, old)
  assert.equal(last().receive, false)
  video.receive(true, state.remoteRequest!)
  assert.equal(last().receive, true)
  video.receive(false, old)
  assert.equal(last().receive, true)
})

test('one static frame arriving before the on signal is enough, even after an SSRC change', async t => {
  const { video, channel, last, state, remote } = call(t)
  stub(t, globalThis, 'MediaStream', class {})
  const baseline = new Map([['old', { type: 'inbound-rtp', kind: 'video', ssrc: 2, framesDecoded: 123 }]])
  video.connected({ getStats: async () => baseline } as unknown as RTCPeerConnection, channel)
  const request = crypto.randomUUID()
  remote({ source: 'screen', state: 'requested', request_id: request })
  video.receive(true)
  assert.equal(last().receive, false)
  await settle()
  assert.equal(last().receive, true)
  remote({ source: 'screen', state: 'on', request_id: request })
  video.sample(baseline as RTCStatsReport)
  assert.equal(state.remoteStream, undefined)
  video.sample(new Map([...baseline,
    ['new', { type: 'inbound-rtp', kind: 'video', ssrc: 3, framesDecoded: 1 }],
  ]) as RTCStatsReport)
  assert.ok(state.remoteStream)
})

test('withdrawing or suspending during the pre-grant sample cannot send late consent', async t => {
  const { video, channel, last, remote } = call(t)
  const wait = Promise.withResolvers<RTCStatsReport>()
  video.connected({ getStats: () => wait.promise } as unknown as RTCPeerConnection, channel)
  remote({ source: 'screen', state: 'requested', request_id: crypto.randomUUID() })
  video.receive(true)
  video.receive(false)
  wait.resolve(new Map() as RTCStatsReport)
  await settle()
  assert.equal(last().receive, false)
})

test('simultaneous displays prefer the caller and require approval from the recipient', t => {
  const caller = call(t, true)
  const recipient = call(t)
  caller.video.share()
  recipient.video.share()
  const a = caller.last()
  const b = recipient.last()
  caller.remote(b)
  recipient.remote(a)
  assert.equal(caller.state.source, 'screen')
  assert.equal(caller.last().receive, false)
  assert.equal(recipient.state.source, 'none')
  assert.equal(recipient.state.remoteCamera, 'requested')
  assert.equal(recipient.last().receive, false)
  recipient.video.receive(true)
  caller.remote(recipient.last())
  assert.equal(caller.state.screenReady, true)
  assert.equal(caller.picks(), 0)
})

for (const reason of ['secure', 'hide', 'restart', 'close', 'withdraw', 'peer-left']) {
  test('discard a late picker result after ' + reason, async t => {
    const { video, screen, attached, remote, last, start } = call(t)
    const pending = Promise.withResolvers<MediaStream>()
    stub(t, navigator.mediaDevices, 'getDisplayMedia', () => pending.promise)
    video.share()
    remote({ reply_to: last().request_id, receive: true })
    video.share()
    if (reason === 'restart') start(2)
    if (reason === 'close') video.close()
    if (reason === 'secure') video.secure()
    if (reason === 'hide') video.hide()
    if (reason === 'withdraw') remote({ reply_to: last().request_id, receive: false })
    if (reason === 'peer-left') {
      video.peerLeft()
      video.share()
      assert.equal(last().source, 'none')
    }
    pending.resolve(screen.stream)
    await settle()
    assert.equal(screen.track.readyState, 'ended')
    assert.equal(attached.length, 0)
  })
}

test('a late response is declined even if a background tab delayed its timeout', t => {
  const { video, remote, last } = call(t)
  let now = 0
  t.mock.method(Date, 'now', () => now)
  remote({ source: 'screen', state: 'requested', request_id: crypto.randomUUID() })
  now += 20_001
  video.receive(true)
  assert.equal(last().receive, false)
})

test('a display without a lock signal is released when the window loses focus', async t => {
  const { video, remote, last, screen } = call(t)
  video.share()
  remote({ reply_to: last().request_id, receive: true })
  video.share()
  await settle()
  assert.equal(last().state, 'on')
  video.lostFocus()
  assert.equal(screen.track.readyState, 'ended')
  assert.equal(last().source, 'none')
})

test('a late stop never opens the camera and a stale choose action never starts a new request', async t => {
  const { video, last, remote, state, picks } = call(t)
  video.share('')
  const id = state.screenRequest!
  remote({ reply_to: id, receive: true })
  video.share('')
  assert.equal(picks(), 0)
  video.secure()
  video.setCamera(false)
  video.share(id)
  await settle()
  assert.equal(last().source, 'none')
  assert.equal(picks(), 0)
  assert.equal(state.localStream, undefined)
})

test('a screen ends on downgrade, savings and manual camera cap survive the new generation', async t => {
  const { video, screen, remote, start, state, last } = call(t)
  video.setQuality('480p')
  video.setSavings('mobile', true)
  assert.equal(last().receive_limit, '360p')
  video.share()
  remote({ reply_to: last().request_id, receive: true })
  video.share()
  await settle()
  start(2)
  assert.equal(screen.track.readyState, 'ended')
  assert.equal(last().receive_limit, '360p')
  assert.equal(last().source, 'none')
  video.start(3, frame => assert.equal(frame.type, 'media'))
  assert.equal(state.canShare, false)
  video.setSavings('mobile', false)
  assert.match(state.qualityReason!, /480p/)
  assert.equal(state.quality, '480p')
})

test('no raw transmission if the effect is unavailable before or during a camera call', async t => {
  const first = call(t)
  first.video.blur(true)
  assert.equal(await first.video.open(), false)
  assert.equal(first.attached.length, 0)
  assert.equal(first.camera.track.readyState, 'ended')
  const second = call(t)
  await second.video.open()
  second.remote({ reply_to: second.last().request_id, receive: true })
  await settle()
  second.video.blur(true)
  assert.equal(second.camera.track.readyState, 'ended')
  assert.equal(second.attached.at(-1), null)
  assert.equal(second.state.blurred, true)
  assert.equal(second.last().source, 'none')
})

test('no screen request past timeout, including after a late grant', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const { video, last, remote, picks } = call(t)
  video.share()
  const id = last().request_id
  t.mock.timers.tick(20_001)
  remote({ reply_to: id, receive: true })
  assert.equal(picks(), 0)
  assert.equal(last().source, 'none')
})

test('traffic limits use a physical network signal, never guessed throughput', () => {
  const net = Object.assign(new EventTarget(), { effectiveType: '3g', type: 'wifi', saveData: false })
  assert.equal(mobileAvailable(net), true)
  assert.equal(saving('mobile', net), false)
  net.type = 'cellular'
  assert.equal(saving('mobile', net), true)
  net.type = 'unknown'
  net.saveData = true
  assert.equal(mobileAvailable(net), false)
  assert.equal(saving('mobile', net), true)
  assert.equal(saving('off', net), false)
  assert.equal(saving('always', net), true)
})

test('screen bitrate falls with mobile limit and scaling preserves portrait aspect ratio', async () => {
  const quality = new VideoQuality()
  let encoding: RTCRtpEncodingParameters = {}
  const sender = { getParameters: () => ({ encodings: [{}] }),
    async setParameters(value: RTCRtpSendParameters) { encoding = value.encodings[0] } } as RTCRtpSender
  const track = capture().stream.getVideoTracks()[0]
  quality.configure('480p', 'auto', false, true)
  await quality.apply(sender, track)
  assert.deepEqual(encoding, { maxBitrate: 750_000, maxFramerate: 10, scaleResolutionDownBy: 1 })
  quality.configure('480p', '360p', false, true)
  await quality.apply(sender, track)
  assert.equal(encoding.maxBitrate, 360_000)
  assert.equal(encoding.scaleResolutionDownBy, 1280 / 854)
})

test('stats use only local RTP rows, preserve totals on resets, and never expose candidates', () => {
  const counter = new Statistics()
  const sample = (n: number, ssrc = 1) => new Map([
    ['t', { type: 'transport', selectedCandidatePairId: 'p' }],
    ['p', { localCandidateId: 'l', remoteCandidateId: 'r', currentRoundTripTime: .043 }],
    ['l', { candidateType: 'host', address: 'secret' }],
    ['r', { candidateType: 'relay' }],
    ['a', { type: 'inbound-rtp', kind: 'audio', ssrc, bytesReceived: n * 1000, packetsReceived: n * 99, packetsLost: n }],
    ['v', { type: 'outbound-rtp', kind: 'video', codecId: 'codec', bytesSent: n * 25000,
      packetsSent: n * 100, remoteId: 'feedback', framesPerSecond: 15, frameWidth: 640, frameHeight: 360 }],
    ['codec', { mimeType: 'video/H264' }],
    ['feedback', { type: 'remote-inbound-rtp', kind: 'video', bytesReceived: n * 25000, packetsLost: n * 2 }],
  ]) as RTCStatsReport
  assert.equal(counter.sample(sample(1), 0).videoOut?.kbps, undefined)
  const snapshot = counter.sample(sample(2), 2000)
  assert.equal(snapshot.route, 'relay')
  assert.equal(snapshot.rtt, 43)
  assert.equal(snapshot.received, 2000)
  assert.equal(snapshot.sent, 50000)
  assert.equal(snapshot.audioIn?.loss, 1)
  assert.deepEqual(snapshot.videoOut, { codec: 'H264', width: 640, height: 360, fps: 15, kbps: 100, loss: 2 })
  assert.ok(!JSON.stringify(snapshot).includes('secret'))
  const reset = counter.sample(sample(1, 2), 4000)
  assert.equal(reset.videoOut?.kbps, undefined)
  assert.equal(reset.audioIn?.loss, undefined)
  assert.equal(reset.sent, 75000)
  assert.equal(reset.received, 3000)
})

test('a rejecting gateway gets one legacy retry with a fresh ticket and the same TURN policy', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const sockets: WebSocket[] = []
  const tickets: string[] = []
  const policies: string[] = []
  stub(t, globalThis, 'location', { origin: 'https://test.local' })
  stub(t, globalThis, 'Audio', class { pause() {} })
  stub(t, globalThis, 'WebSocket', class {
    static OPEN = 1
    readyState = 1
    url: string
    constructor(url: string) { this.url = url; sockets.push(this as unknown as WebSocket) }
    close() {}
    send(data: string) { tickets.push(data) }
  })
  stub(t, globalThis, 'RTCPeerConnection', class {
    constructor(config: RTCConfiguration) { this.setConfiguration(config) }
    setConfiguration(config: RTCConfiguration) { policies.push(config.iceTransportPolicy!) }
    close() {}
  })
  let ticket = 0
  const api = { ticket: async () => ({ ticket: String(++ticket), video_enabled: true, relay_only: true, ice_servers: [] }) }
  const peer = new VoicePeer(api as unknown as CallAPI, 'id', false, capture().stream, {
    ended: () => assert.fail('Unexpected hangup'), status: () => {}, playback: () => {},
  }, new CallVideo(() => crypto.randomUUID(), () => {}))
  t.after(() => peer.close())
  peer.start()
  await settle()
  for (let i = 0; i < 3; i++) {
    assert.equal(sockets[i].url, 'wss://test.local/v1/calls/signal' + (i ? '' : '?media=2'))
    sockets[i].onopen!(new Event('open'))
    sockets[i].onerror!(new Event('error'))
    t.mock.timers.tick(900)
    await settle()
  }
  assert.deepEqual(policies.slice(0, 3), ['relay', 'relay', 'relay'])
  assert.deepEqual(tickets, ['{"ticket":"1"}', '{"ticket":"2"}', '{"ticket":"3"}'])
})
