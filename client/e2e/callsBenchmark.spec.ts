import { randomBytes } from 'node:crypto'
import { existsSync, writeFileSync } from 'node:fs'
import { setTimeout as sleep } from 'node:timers/promises'
import { expect, test, type Page } from '@playwright/test'
import { button, field, find, register } from './chat'
import { invitePair } from './invites'

const output = process.env.SIMPLECHAT_E2E_CALL_REPORT
test.skip(!output, 'Run explicitly on a disposable deployment with a fresh report path')
test.skip(({ browserName }) => browserName !== 'chromium', 'Requires virtual capture devices')
test.use({
  launchOptions: { args: [
    '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream',
    ...(process.env.SIMPLECHAT_E2E_CALL_BLOCK_UDP === '1'
      ? ['--force-webrtc-ip-handling-policy=disable_non_proxied_udp'] : []),
  ] },
})

type Probe = Window & {
  benchmark: {
    messages: Map<string, number>
    hints: number[]
    waitVideo?: boolean
    signal?: WebSocket
    generation?: number
    started?: number
    version?: number
    peer?: RTCPeerConnection
    connected?: number
    audio?: number
    video?: number
  }
}

// Both pages share the host clock. Keep epoch milliseconds for comparison with
// the POST request timing. Never export frame bodies, tickets or ICE addresses.
async function observe(page: Page) {
  await page.addInitScript(() => {
    const now = () => performance.timeOrigin + performance.now()
    const state: Probe['benchmark'] = { messages: new Map(), hints: [] }
    ;(window as unknown as Probe).benchmark = state
    window.WebSocket = new Proxy(WebSocket, {
      construct(target, args) {
        const socket = Reflect.construct(target, args) as WebSocket
        const path = new URL(socket.url).pathname
        if (path === '/v1/events') {
          socket.addEventListener('message', event => {
            const frame = JSON.parse(event.data)
            if (frame.type === 'call.changed') state.hints.push(now())
            if (frame.type === 'chat.changed' && !state.messages.has(frame.last_event_seq)) {
              state.messages.set(frame.last_event_seq, now())
            }
          })
        } else if (path === '/v1/calls/signal') {
          state.signal = socket
          socket.addEventListener('message', event => {
            const frame = JSON.parse(event.data)
            if (socket === state.signal && frame.type === 'start') {
              state.generation = frame.generation
              state.version = frame.media_version ?? 1
              state.started = now()
            }
          })
        }
        return socket
      },
    })
    const add = RTCPeerConnection.prototype.addTrack
    RTCPeerConnection.prototype.addTrack = function(track, ...streams) {
      if (track.kind === 'audio') {
        state.peer = this
        state.connected = state.audio = state.video = undefined
        this.addEventListener('connectionstatechange', () => {
          if (state.peer === this && this.connectionState === 'connected') state.connected ??= now()
        })
        // Measure the first incoming audio samples leaving the jitter buffer
        // and the first decoded video frame. Neither measures speaker output.
        const sample = async () => {
          if (this.connectionState === 'closed' || state.peer !== this) return
          const stats = await this.getStats()
          if (state.peer !== this) return
          for (const row of stats.values()) {
            if (row.type !== 'inbound-rtp') continue
            if (row.kind === 'audio' && row.jitterBufferEmittedCount > 0) state.audio ??= now()
            if (row.kind === 'video' && row.framesDecoded > 0) state.video ??= now()
          }
          if (!state.audio || (state.waitVideo && !state.video)) setTimeout(sample, 20)
        }
        void sample()
      }
      return add.call(this, track, ...streams)
    }
  })
}

async function post(page: Page, path: RegExp, label: string) {
  const [response] = await Promise.all([
    page.waitForResponse(r => r.request().method() === 'POST' && path.test(new URL(r.url()).pathname)),
    button(page, label).click(),
  ])
  expect(response.status()).toBeGreaterThanOrEqual(200)
  expect(response.status()).toBeLessThan(300)
  await response.finished()
  const { startTime, responseEnd } = response.request().timing()
  expect(responseEnd).toBeGreaterThan(0)
  return { startTime, responseEnd, response }
}

type Phase = {
  name: 'chat' | 'audio' | 'video'
  ok: boolean
  started_at_ms: number
  finished_at_ms?: number
  messages: { ack_ms: number; delivery_ms: number }[]
  create_to_hint_ms?: number
  peers?: Awaited<ReturnType<typeof media>>[]
  reconnect_ms?: number
}

// Optional two-way handoff to ops/load/browser_calls.py. Both Docker snapshots
// happen before proceeding, so setup and the following phase stay out of the window.
async function boundary(name: Phase['name'], action: 'start' | 'finish') {
  const directory = process.env.SIMPLECHAT_E2E_CALL_SYNC
  if (!directory) return
  const marker = directory + '/' + name + '.' + action
  writeFileSync(marker, '', { flag: 'wx' })
  const deadline = Date.now() + 20_000
  while (!existsSync(marker + '.done')) {
    if (Date.now() > deadline) throw Error('Timed out waiting for resource observation')
    await sleep(5)
  }
}

async function messages(alice: Page, bob: Page, phase: Phase, count: number) {
  const start = Date.now()
  for (let i = 0; i < count; i++) {
    await sleep(Math.max(0, start + i * 1000 - Date.now()))
    const text = phase.name + ' ' + i
    await field(alice, 'Сообщение').fill(text)
    const { response, startTime, responseEnd } = await post(alice, /^\/v1\/chats\/[^/]+\/messages$/, 'Отправить')
    const seq: string = (await response.json()).created_seq
    await expect(bob.getByTestId('message-history').getByText(text, { exact: true })).toBeVisible()
    await bob.waitForFunction(seq => (window as unknown as Probe).benchmark.messages.has(seq), seq)
    const received = await bob.evaluate(seq => (window as unknown as Probe).benchmark.messages.get(seq)!, seq)
    expect(received).toBeGreaterThanOrEqual(startTime)
    phase.messages.push({ ack_ms: responseEnd, delivery_ms: received - startTime })
  }
  await sleep(Math.max(0, start + count * 1000 - Date.now()))
}

async function media(page: Page, accept: number, video: boolean) {
  await page.waitForFunction(video => {
    const state = (window as unknown as Probe).benchmark
    return state.connected && state.audio && (!video || state.video)
  }, video, { timeout: 20_000 })
  const stats = await page.evaluate(async () => {
    const { peer, connected, audio, video, version } = (window as unknown as Probe).benchmark
    const report = await peer!.getStats()
    const transport = [...report.values()].find(s => s.type === 'transport' && s.selectedCandidatePairId)
    const pair = transport && report.get(transport.selectedCandidatePairId)
    const types = pair && [pair.localCandidateId, pair.remoteCandidateId].map(id => report.get(id)?.candidateType)
    const route = types?.every(Boolean) ? (types.includes('relay') ? 'relay' : 'direct') : 'unknown'
    return { connected, audio, video, version, route }
  })
  if (video) expect(stats.version).toBe(2)
  expect(stats.route).toMatch(/^(direct|relay)$/)
  const expected = process.env.SIMPLECHAT_E2E_CALL_ROUTE
  if (expected) expect(stats.route).toBe(expected)
  return {
    route: stats.route,
    accept_to_connected_ms: stats.connected! - accept,
    accept_to_audio_ms: stats.audio! - accept,
    accept_to_video_ms: video ? stats.video! - accept : undefined,
  }
}

async function reconnect(pages: Page[]) {
  const { before, generation } = await pages[0].evaluate(() => {
    const state = (window as unknown as Probe).benchmark
    const before = performance.timeOrigin + performance.now()
    state.signal!.close()
    return { before, generation: state.generation! }
  })
  const resumed = await Promise.all(pages.map(async page => {
    await page.waitForFunction(gen => {
      const state = (window as unknown as Probe).benchmark
      return state.generation! > gen && state.signal?.readyState === WebSocket.OPEN
    }, generation, { timeout: 12_000 })
    const packets = () => page.evaluate(async () => {
      const { peer, started } = (window as unknown as Probe).benchmark
      const stats = await peer!.getStats()
      const audio = [...stats.values()].find(row => row.type === 'inbound-rtp' && row.kind === 'audio')
      return { started: started!, received: Number(audio?.packetsReceived ?? 0) }
    })
    const initial = await packets()
    await expect.poll(async () => (await packets()).received).toBeGreaterThan(initial.received)
    return initial.started
  }))
  return Math.max(...resumed) - before
}

test('Переписка, аудио и видео v2 с восстановлением сигнализации', async ({ page: alice, browser, baseURL }) => {
  const seconds = Number(process.env.SIMPLECHAT_E2E_CALL_HOLD_SECONDS ?? 3)
  if (!Number.isSafeInteger(seconds) || seconds < 1) throw Error('Invalid SIMPLECHAT_E2E_CALL_HOLD_SECONDS')
  test.setTimeout(150_000 + seconds * 3000)
  const report: { ok: boolean; phases: Phase[]; failed_at?: string } = { ok: false, phases: [] }
  const bob = await browser.newPage({ baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' })
  const pages = [alice, bob]
  let stage = 'setup'
  try {
    const [a, b] = invitePair('BA', 'BB')
    const suffix = randomBytes(6).toString('hex')
    const name = 'boris_' + suffix
    await Promise.all(pages.map(observe))
    await Promise.all([register(alice, a, 'alice_' + suffix, 'Алиса'), register(bob, b, name, 'Борис')])
    await button(alice, 'Новый чат').click()
    await find(alice, name)
    await button(alice, 'Открыть чат').click()
    await field(alice, 'Сообщение').fill('Привет')
    await button(alice, 'Отправить').click()
    await bob.getByTestId('chat-row-' + alice.url().split('/').pop()).click()
    await expect(bob.getByTestId('message-history').getByText('Привет', { exact: true })).toBeVisible()
    for (const name of ['chat', 'audio', 'video'] as const) {
      await boundary(name, 'start')
      const phase: Phase = { name, started_at_ms: Date.now(), ok: false, messages: [] }
      report.phases.push(phase)
      if (name !== 'chat') {
        const video = name === 'video'
        stage = 'call'
        await Promise.all(pages.map(page => page.evaluate(video => {
          (window as unknown as Probe).benchmark.waitVideo = video
        }, video)))
        const dial = await post(alice, /^\/v1\/calls$/, video ? 'Видеозвонок' : 'Позвонить')
        await bob.waitForFunction(t => (window as unknown as Probe).benchmark.hints.some(h => h >= t), dial.startTime)
        const hint = await bob.evaluate(t => (window as unknown as Probe).benchmark.hints.find(h => h >= t), dial.startTime)
        phase.create_to_hint_ms = hint! - dial.startTime
        const accept = await post(bob, /^\/v1\/calls\/[^/]+\/accept$/, video ? 'Ответить с видео' : 'Принять')
        stage = 'media'
        phase.peers = await Promise.all(pages.map(page => media(page, accept.startTime, video)))
        if (video) await Promise.all(pages.map(page => button(page, 'Свернуть').click()))
      }
      stage = 'messages'
      await messages(alice, bob, phase, seconds)
      if (name !== 'chat') {
        stage = 'reconnect'
        phase.reconnect_ms = await reconnect(pages)
        stage = 'hangup'
        await button(alice, 'Завершить звонок').click()
        for (const page of pages) await expect(button(page, 'Завершить звонок')).toHaveCount(0)
      }
      phase.finished_at_ms = Date.now()
      phase.ok = true
      await boundary(name, 'finish')
    }
    report.ok = true
  } finally {
    if (!report.ok) report.failed_at = stage
    writeFileSync(output!, JSON.stringify(report, null, 2) + '\n', { flag: 'wx' })
    await bob.close()
  }
})
