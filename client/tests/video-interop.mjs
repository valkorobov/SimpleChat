// Run from tests/check-voice-peer.sh --web. The harness relays only signaling
// between localhost peers. No chat accounts, persisted ICE data or real media.
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { once } from 'node:events'
import { readFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { setTimeout as sleep } from 'node:timers/promises'
import { chromium } from '@playwright/test'
import ts from 'typescript'
import WebSocket from 'ws'

async function open(page, url, caller) {
  // Load the app's TypeScript directly, without serving project files on a port.
  await page.route('**/*.ts', route => {
    const path = new URL(route.request().url()).pathname
    if (!path.startsWith('/src/') || !path.endsWith('.ts')) return route.abort()
    const { outputText } = ts.transpileModule(readFileSync('.' + path, 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ESNext },
    })
    return route.fulfill({ contentType: 'text/javascript', body: outputText })
  })
  await page.goto(url.replace('ws:', 'http:'))
  await page.click('button')
  await page.evaluate(async ({ url, caller }) => {
    const { VoicePeer } = await import('/src/features/calls/peer.ts')
    const { CallVideo } = await import('/src/features/calls/video.ts')
    window.WebSocket = class extends WebSocket { constructor() { super(url) } }
    // Never open a real screen picker or request system idle permission.
    Object.defineProperty(window, 'IdleDetector', { value: undefined })
    let captures = 0
    navigator.mediaDevices.getDisplayMedia = async () => {
      ++captures
      const canvas = document.createElement('canvas')
      canvas.width = 480
      canvas.height = 270
      const context = canvas.getContext('2d')
      const screen = canvas.captureStream(12)
      const timer = setInterval(() => {
        if (!screen.active) return clearInterval(timer)
        context.fillStyle = Math.floor(performance.now() / 120) % 2 ? '#f00' : '#0ff'
        context.fillRect(0, 0, canvas.width, canvas.height)
      }, 50)
      return screen
    }
    const mic = await navigator.mediaDevices.getUserMedia({ audio: true })
    const api = { ticket: async () => ({ ticket: 'web', video_enabled: true, ice_servers: [] }) }
    const state = {}
    const video = new CallVideo(() => crypto.randomUUID(), patch => Object.assign(state, patch))
    const events = { ended() { state.ended = true }, status() {}, playback() {} }
    const peer = new VoicePeer(api, 'test', caller, mic, events, video)
    peer.start()
    window.toggle = () => video.toggle()
    window.share = () => video.share()
    window.receive = allow => video.receive(allow)
    window.savings = active => video.setSavings(active ? 'always' : 'off', active)
    window.sample = async () => {
      const stats = await peer.pc.getStats()
      const stream = type => [...stats.values()].find(x => x.type === type && x.kind === 'video')
      const inbound = stream('inbound-rtp')
      return {
        video: inbound?.framesDecoded ?? 0, visible: !!state.remoteStream, ended: state.ended,
        width: inbound?.frameWidth, source: state.source, remote: state.remoteSource, captures,
        camera: state.camera, remoteCamera: state.remoteCamera, screenReady: state.screenReady,
        reason: state.qualityReason, audio: peer.pc.getSenders().filter(s => s.track?.kind === 'audio').length,
        rx: stats.get(inbound?.codecId)?.mimeType, tx: stats.get(stream('outbound-rtp')?.codecId)?.mimeType,
      }
    }
  }, { url, caller })
}

async function test(browser, nativeCaller) {
  const page = await browser.newPage()
  const path = '/' + randomUUID()
  const http = createServer((_, response) => {
    response.writeHead(200, { 'Content-Type': 'text/html' })
    response.end('<button>Call</button>')
  })
  const server = new WebSocket.Server({ server: http, path })
  http.listen(0, '127.0.0.1')
  await once(http, 'listening')
  const url = 'ws://127.0.0.1:' + http.address().port + path
  const sockets = new Map()
  const send = (side, frame) => sockets.get(side).send(JSON.stringify(frame))
  const start = generation => {
    for (const side of ['web', 'ios']) send(side, { type: 'start', generation,
      ...(generation === 2 ? { media_version: 2 } : {}) })
  }
  let ios, offers = 0
  server.on('connection', socket => {
    let side
    socket.on('message', data => {
      const frame = JSON.parse(data)
      if (frame.ticket) {
        side = frame.ticket
        sockets.set(side, socket)
        send(side, { type: 'ready' })
        if (sockets.size === 2) start(1)
      } else if (frame.type === 'test.stats') ios = frame
      else if (['offer', 'answer', 'media', 'media_v2', 'ice'].includes(frame.type)) {
        if (frame.type.startsWith('media')) assert.equal(frame.type, frame.generation === 2 ? 'media_v2' : 'media')
        if (frame.type === 'offer') offers++
        send(side === 'ios' ? 'web' : 'ios', frame)
      }
    })
  })
  const native = spawn('xcrun', ['simctl', 'spawn', process.env.SIMPLECHAT_SIMULATOR ?? 'booted',
    process.argv[2], url, nativeCaller ? 'caller' : 'callee'], { stdio: 'inherit' })
  const exited = once(native, 'exit')
  const ping = setInterval(() => {
    if (sockets.get('web')?.readyState === WebSocket.OPEN) send('web', { type: 'ping' })
  }, 4000)
  async function wait(stage, predicate) {
    const limit = Date.now() + 10_000
    while (Date.now() < limit) {
      assert.equal(native.exitCode, null, 'iOS stopped unexpectedly')
      if (sockets.size === 2) {
        send('ios', { type: 'test.stats' })
        if (ios) {
          const web = await page.evaluate(() => sample())
          assert.ok(!web.ended)
          assert.equal(web.audio, 1)
          if (predicate(ios, web)) return { ...ios, web }
        }
      }
      await sleep(100)
    }
    throw Error('Timed out waiting for ' + stage)
  }
  try {
    await open(page, url, !nativeCaller)
    const voice = await wait('voice', ios => ios.audio > 1)
    await page.evaluate(() => toggle())
    const request = await wait('consent', ios => ios.remote === 'requested')
    assert.equal(request.video, 0)
    send('ios', { type: 'test.allow' })
    const one = await wait('one camera', ios => ios.video > 2 && ios.remote === 'on' && ios.audio > voice.audio)
    assert.equal(one.camera, 'off')
    assert.equal(one.web.video, 0)
    send('ios', { type: 'test.camera' })
    const both = await wait('both cameras', (ios, web) => web.visible && web.video > 2 &&
      ios.video > one.video && ios.audio > one.audio)
    assert.equal(both.web.rx, 'video/H264')
    assert.equal(both.web.tx, 'video/H264')
    assert.equal(offers, 1)
    start(2)
    const restored = await wait('ICE restart', (ios, web) => offers === 2 && ios.remote === 'on' && web.visible
      && ios.video > both.video + 5 && web.video > both.web.video + 5 && ios.audio > both.audio)
    send('ios', { type: 'test.limit' })
    await wait('iOS receive limit', (ios, web) => ios.limitHeight === 360 && web.reason?.startsWith('360p'))
    send('ios', { type: 'test.release' })
    await wait('released limit', (ios, web) => ios.limitHeight > 360 && !web.reason?.startsWith('360p'))
    await page.evaluate(() => savings(true))
    await wait('web receive limit', ios => ios.limitHeight === 360)
    await page.evaluate(() => savings(false))
    await wait('released limit', ios => ios.limitHeight > 360)

    send('ios', { type: 'test.request' })
    await wait('screen offer', (ios, web) => web.remote === 'screen' && web.remoteCamera === 'requested'
      && !web.visible && !ios.screenReady)
    await page.evaluate(() => receive(true))
    await wait('screen approval', ios => ios.screenReady && ios.camera === 'requested')
    send('ios', { type: 'test.choose' })
    const shared = await wait('iOS screen', (ios, web) => web.visible && web.width === 384 &&
      ios.camera === 'on' && ios.remote === 'on' && ios.audio > restored.audio)
    await page.evaluate(() => receive(false))
    await wait('withdrawal', (ios, web) => !web.visible && ios.source === 'none')

    await page.evaluate(() => share())
    const pending = await wait('web screen offer', ios => ios.remoteSource === 'screen' && ios.remote === 'requested')
    assert.equal(pending.web.captures, 0)
    send('ios', { type: 'test.allow' })
    const ready = await wait('web screen approval', (_, web) => web.screenReady)
    assert.equal(ready.web.captures, 0)
    await page.evaluate(() => share())
    const displaying = await wait('web screen', (ios, web) => ios.remote === 'on' && ios.video > ready.video &&
      web.captures === 1 && web.source === 'screen' && ios.audio > shared.audio)
    assert.equal(offers, 2)
    start(3)
    await wait('legacy restart', (ios, web) => offers === 3 && !web.visible && web.source === 'none' &&
      ios.remote === 'off' && ios.camera === 'off' && ios.audio > displaying.audio)
    console.log(nativeCaller ? 'iOS → Web' : 'Web → iOS', 'H.264, cameras, audio, limits, screen consent and rollback OK')
  } finally {
    clearInterval(ping)
    if (sockets.get('ios')?.readyState === WebSocket.OPEN) send('ios', { type: 'test.end' })
    await page.close()
    await Promise.race([exited, sleep(1500, undefined, { ref: false })])
    for (const client of server.clients) client.terminate()
    server.close()
    http.close()
  }
}

const browser = await chromium.launch({ args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] })
try {
  await test(browser, false)
  await test(browser, true)
} finally { await browser.close() }
