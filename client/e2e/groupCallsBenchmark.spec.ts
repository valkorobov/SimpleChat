import { randomUUID } from 'node:crypto'
import { readFileSync, writeFileSync, existsSync } from 'node:fs'
import { setTimeout as sleep } from 'node:timers/promises'
import { expect, test, type Page } from '@playwright/test'
import { groupMediaBundle } from './fixtures/groupMediaBundle'
import type {} from './fixtures/groupMedia'

const output = process.env.SIMPLECHAT_E2E_GROUP_REPORT
const clients = Number(process.env.SIMPLECHAT_E2E_GROUP_CLIENTS ?? 3)
const cameras = Number(process.env.SIMPLECHAT_E2E_GROUP_CAMERAS ?? clients)
const seconds = Number(process.env.SIMPLECHAT_E2E_GROUP_SECONDS ?? 10)
const fullStack = process.env.SIMPLECHAT_E2E_GROUP_SESSION
const origin = fullStack ? 'https://localhost:19884' : 'http://127.0.0.1:17887'

test.skip(!output, 'Requires the isolated ops/livekit/probe stack and a new report path')
test.use({ launchOptions: { args: [
  '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream',
  '--autoplay-policy=no-user-gesture-required',
  ...(process.env.SIMPLECHAT_E2E_GROUP_BLOCK_UDP === '1' ? ['--force-webrtc-ip-handling-policy=disable_non_proxied_udp'] : []),
] } })

type Sample = {
  audio: number; video: number; bytesReceived: number; bytesSent: number; packetsLost: number
  framesDecoded: number; framesDropped: number; maxJitterMs: number; rttMs: number
}
type Probe = Window & { sample: () => Promise<Sample>; first: { audio?: number; video?: number } }

async function observe(page: Page) {
  await page.addInitScript(() => {
    const probe = window as unknown as Probe
    const peers = new Set<RTCPeerConnection>()
    window.RTCPeerConnection = new Proxy(RTCPeerConnection, {
      construct(target, args) {
        const pc = Reflect.construct(target, args) as RTCPeerConnection
        peers.add(pc)
        return pc
      },
    })
    probe.first = {}
    probe.sample = async () => {
      const row: Sample = { audio: 0, video: 0, bytesReceived: 0, bytesSent: 0,
        packetsLost: 0, framesDecoded: 0, framesDropped: 0, maxJitterMs: 0, rttMs: 0 }
      for (const pc of peers) {
        if (pc.connectionState !== 'connected') continue
        for (const r of (await pc.getStats()).values()) {
          if (r.type === 'inbound-rtp') {
            if (r.kind === 'audio' && r.jitterBufferEmittedCount > 0) row.audio++
            if (r.kind === 'video' && r.framesDecoded > 0) row.video++
            row.bytesReceived += r.bytesReceived || 0
            row.packetsLost += r.packetsLost || 0
            row.framesDecoded += r.framesDecoded || 0
            row.framesDropped += r.framesDropped || 0
            row.maxJitterMs = Math.max(row.maxJitterMs, (r.jitter || 0) * 1000)
          } else if (r.type === 'outbound-rtp') row.bytesSent += r.bytesSent || 0
          else if (r.type === 'candidate-pair' && r.nominated) row.rttMs = (r.currentRoundTripTime || 0) * 1000
        }
      }
      if (row.audio) probe.first.audio ??= performance.now()
      if (row.video) probe.first.video ??= performance.now()
      return row
    }
  })
}

test('group adapter receives media, releases devices and enforces removal', async ({ browser }) => {
  expect(Number.isInteger(clients) && clients >= 3 && clients <= 8).toBeTruthy()
  expect(Number.isInteger(cameras) && cameras >= 0 && cameras <= clients).toBeTruthy()
  expect(Number.isFinite(seconds) && seconds > 0).toBeTruthy()
  test.setTimeout((90 + seconds) * 1000)
  const content = await groupMediaBundle()
  const room = 'sc-' + randomUUID()
  const pages = await Promise.all(Array.from({ length: clients }, () => browser.newPage()))
  try {
    const calls: {identity: string; token: string}[] | undefined = fullStack
      ? JSON.parse(readFileSync(fullStack, 'utf8')) : undefined
    const grants = await Promise.all(pages.map(async (page, index) => {
      await observe(page)
      if (calls) {
        const cdp = await page.context().newCDPSession(page)
        await cdp.send('Network.enable')
        cdp.on('Network.webSocketHandshakeResponseReceived', ({ response }) => {
          if (response.status !== 101) console.log('SFU handshake HTTP', response.status)
        })
        cdp.on('Network.loadingFailed', event => {
          if (event.blockedReason) console.log('Browser blocked', event.type, event.blockedReason)
        })
        page.on('console', msg => {
          const reason = msg.text().match(/ERR_[A-Z_]+|Mixed Content|Local Network Access|Permission denied|SecurityError|CORS policy/)
          if (reason) console.log('Browser diagnostics', reason[0])
        })
      }
      if (calls) {
        await page.goto(origin + '/v1/calls/rooms/config')
        await page.setContent('<body></body>')
      } else await page.goto(origin)
      await page.addScriptTag({ content })
      if (calls) return calls[index]
      const response = await fetch(origin + '/token', { method: 'POST', body: JSON.stringify({ room }) })
      expect(response.status).toBe(200)
      return await response.json() as { identity: string; token: string }
    }))
    let active = 0
    const measurements = await Promise.all(pages.map(async (page, index) => {
      const camera = index < cameras
      const start = await page.evaluate(({ token, camera, url }) => {
        const start = performance.now()
        window.join({ url, token, mic: true, camera })
        return start
      }, { token: grants[index].token, camera, url: fullStack ? 'ws://127.0.0.1:19880' : 'ws://127.0.0.1:17880' })
      const expected = { audio: clients - 1, video: cameras - Number(camera) }
      await expect.poll(async () => page.evaluate(async () => {
        const { audio, video } = await (window as unknown as Probe).sample()
        return { audio, video, state: window.media?.state }
      }), { timeout: 25_000, intervals: [75] }).toEqual({ ...expected, state: 'connected' })
      const before = await page.evaluate(async () => (window as unknown as Probe).sample())
      if (fullStack) {
        if (++active === clients) writeFileSync(fullStack + '.ready', '')
        while (!existsSync(fullStack + '.stop')) {
          expect(await page.evaluate(() => window.media?.state)).toBe('connected')
          await sleep(500)
        }
      } else await sleep(seconds * 1000)
      const { after, first } = await page.evaluate(async () => ({
        after: await (window as unknown as Probe).sample(), first: (window as unknown as Probe).first,
      }))
      expect(after).toMatchObject(expected)
      expect(await page.evaluate(() => window.media?.participants.filter(p => !p.local && p.mic).length)).toBe(clients - 1)
      expect(after.bytesReceived).toBeGreaterThan(before.bytesReceived)
      if (expected.video) expect(after.framesDecoded).toBeGreaterThan(before.framesDecoded)
      return { before, after, firstAudioMs: first.audio! - start, firstVideoMs: first.video && first.video - start }
    }))
    if (fullStack) writeFileSync(fullStack + '.measured', '')
    else {
      const { identity } = grants[0]
      const removed = await fetch(origin + '/revoke', { method: 'POST', body: JSON.stringify({ room, identity }) })
      expect(removed.status).toBe(200)
    }
    await expect.poll(() => pages[0].evaluate(() => window.media?.state), { timeout: 35_000 }).toBe('failed')
    await Promise.all(pages.map(page => page.evaluate(() => window.leave())))
    await Promise.all(pages.map(page => expect.poll(() => page.locator('video, audio').count()).toBe(0)))
    writeFileSync(output!, JSON.stringify({ clients, cameras, seconds, measurements }, null, 2) + '\n', { flag: 'wx' })
  } finally { await Promise.all(pages.map(page => page.close())) }
})
