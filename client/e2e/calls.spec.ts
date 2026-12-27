import { randomBytes } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { button, field, find, register } from './chat'
import { invitePair } from './invites'

test.skip(process.env.SIMPLECHAT_E2E_CALLS !== '1', 'Requires a call-enabled test deployment')
test.skip(({ browserName }) => browserName !== 'chromium', 'Uses Chromium virtual microphone flags')
test.use({
  launchOptions: { args: [
    '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream',
    ...(process.env.SIMPLECHAT_E2E_CALL_BLOCK_UDP === '1'
      ? ['--force-webrtc-ip-handling-policy=disable_non_proxied_udp'] : []),
  ] },
})

type Probe = Window & {
  voice: { peer?: RTCPeerConnection; microphone?: MediaStreamTrack; signal?: WebSocket; rounds: number; sockets: number }
}

// Keep the real WebRTC engine, fake only the physical microphone. Observe
// packet counts and track state independently of the application's call UI.
async function observe(page: Page) {
  await page.addInitScript(() => {
    const probe = (window as unknown as Probe).voice = { rounds: 0, sockets: 0 } as Probe['voice']
    window.WebSocket = new Proxy(WebSocket, {
      construct(target, args) {
        const ws = Reflect.construct(target, args) as WebSocket
        if (new URL(ws.url).pathname === '/v1/calls/signal') {
          probe.sockets++
          probe.signal = ws
          ws.addEventListener('message', event => {
            if (JSON.parse(event.data).type === 'start') probe.rounds++
          })
        }
        return ws
      },
    })
    const original = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices)
    navigator.mediaDevices.getUserMedia = async constraints => {
      const stream = await original(constraints)
      probe.microphone = stream.getAudioTracks()[0]
      return stream
    }
    const addTrack = RTCPeerConnection.prototype.addTrack
    RTCPeerConnection.prototype.addTrack = function(track, ...streams) {
      probe.peer = this
      return addTrack.call(this, track, ...streams)
    }
  })
}

async function receiving(page: Page) {
  return page.evaluate(async () => {
    const { peer: pc, sockets, rounds, signal } = (window as unknown as Probe).voice
    if (!pc || pc.connectionState !== 'connected') return
    const stats = await pc.getStats()
    const packets = Array.from(stats.values()).find(row =>
      row.type === 'inbound-rtp' && row.kind === 'audio')?.packetsReceived as number | undefined
    if (!packets || packets < 3 || signal?.readyState !== WebSocket.OPEN) return
    for (const transport of stats.values()) {
      if (transport.type !== 'transport') continue
      const pair = stats.get(transport.selectedCandidatePairId)
      if (!pair) continue
      const types = [pair.localCandidateId, pair.remoteCandidateId].map(id => stats.get(id)?.candidateType)
      if (types.every(Boolean)) return { route: types.includes('relay') ? 'relay' : 'direct', packets, sockets, rounds }
    }
  })
}

async function recording(page: Page) {
  return page.evaluate(() => {
    const track = (window as unknown as Probe).voice.microphone
    if (track?.readyState !== 'live') return 'off'
    return track.enabled ? 'on' : 'muted'
  })
}

test('Аудиозвонок, ответ на одной вкладке, звук в обе стороны и освобождение микрофона', async ({
  page: alice, browser, baseURL,
}, testInfo) => {
  const hold = Number(process.env.SIMPLECHAT_E2E_CALL_HOLD_SECONDS ?? 0)
  if (!Number.isSafeInteger(hold) || hold < 0) throw Error('Invalid SIMPLECHAT_E2E_CALL_HOLD_SECONDS')
  testInfo.setTimeout(testInfo.timeout + hold * 1000)
  const [a, b] = invitePair('CA', 'CB')
  const suffix = randomBytes(6).toString('hex')
  const username = 'boris_' + suffix
  const context = await browser.newContext({
    baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block', viewport: { width: 320, height: 640 },
  })
  try {
    const boris = await context.newPage()
    await Promise.all([observe(alice), observe(boris)])
    await Promise.all([register(alice, a, 'alice_' + suffix, 'Алиса'), register(boris, b, username, 'Борис')])
    await button(alice, 'Новый чат').click()
    await find(alice, username)
    await button(alice, 'Открыть чат').click()
    await field(alice, 'Сообщение').waitFor()
    await expect(button(alice, 'Позвонить')).toHaveCount(0)
    await field(alice, 'Сообщение').fill('Созвонимся?')
    await button(alice, 'Отправить').click()
    const other = await context.newPage()
    await observe(other)
    await other.goto('/chats')
    await button(other, 'Новый чат').waitFor()
    await button(alice, 'Позвонить').click()
    await expect(button(other, 'Принять')).toBeVisible()
    await expect(button(boris, 'Принять')).toBeVisible()
    await expect.poll(() => recording(boris)).toBe('off')
    await expect.poll(() => recording(other)).toBe('off')
    await button(boris, 'Принять').click()
    await expect(button(other, 'Принять')).toHaveCount(0)
    const expected = process.env.SIMPLECHAT_E2E_CALL_ROUTE
    const peers = [alice, boris]
    const routes = expected ? [expected] : ['relay', 'direct']
    for (const page of peers) {
      await expect(button(page, 'Выключить микрофон')).toBeVisible({ timeout: 20_000 })
      if (expected === 'direct' || process.env.SIMPLECHAT_E2E_CALL_BLOCK_UDP === '1') {
        const policy = await page.evaluate(() => (window as unknown as Probe).voice.peer?.getConfiguration().iceTransportPolicy)
        expect(policy, 'Automatic route selection requires SIMPLECHAT_TURN_RELAY_ONLY=0').toBe('all')
      }
      const selected = expect.poll(async () => (await receiving(page))?.route)
      if (expected) await selected.toBe(expected)
      else await selected.toMatch(/^(relay|direct)$/)
    }
    if (hold) {
      const before = await Promise.all(peers.map(receiving))
      await new Promise(resolve => setTimeout(resolve, hold * 1000))
      for (const [index, page] of peers.entries()) {
        const after = await receiving(page)
        expect(after).toMatchObject({ sockets: 1, rounds: 1 })
        expect(routes).toContain(after?.route)
        expect(after?.packets).toBeGreaterThan(before[index]!.packets)
      }
    }
    await button(boris, 'Выключить микрофон').click()
    await expect.poll(() => recording(boris)).toBe('muted')
    await alice.evaluate(() => (window as unknown as Probe).voice.signal!.close())
    for (const page of [alice, boris]) {
      await expect.poll(() => page.evaluate(() => (window as unknown as Probe).voice.rounds))
        .toBeGreaterThanOrEqual(2)
      await expect.poll(async () => (await receiving(page))?.route).toMatch(/^(relay|direct)$/)
    }
    await expect.poll(() => recording(boris)).toBe('muted')
    await button(boris, 'Включить микрофон').click()
    await expect.poll(() => recording(boris)).toBe('on')
    await expect.poll(() => recording(other)).toBe('off')
    await button(alice, 'Завершить звонок').click()
    for (const page of [alice, boris]) {
      await expect(button(page, 'Завершить звонок')).toHaveCount(0)
      await expect.poll(() => recording(page)).toBe('off')
    }
    // A second call verifies that the server released both participant slots.
    await button(alice, 'Позвонить').click()
    await button(boris, 'Отклонить').click()
    await expect.poll(() => recording(alice)).toBe('off')
    await expect.poll(() => recording(boris)).toBe('off')
    await expect(button(other, 'Принять')).toHaveCount(0)

    // Permission denial before the command must never start ringing.
    let invitations = 0
    alice.on('request', request => {
      if (new URL(request.url()).pathname === '/v1/calls' && request.method() === 'POST') invitations++
    })
    await alice.evaluate(() => {
      const get = navigator.mediaDevices.getUserMedia
      navigator.mediaDevices.getUserMedia = async () => {
        navigator.mediaDevices.getUserMedia = get
        throw new DOMException('Denied', 'NotAllowedError')
      }
    })
    await button(alice, 'Позвонить').click()
    await expect(alice.getByText('Разрешите доступ к микрофону в настройках сайта.')).toBeVisible()
    expect(invitations).toBe(0)

    await button(alice, 'Позвонить').click()
    await button(boris, 'Принять').click()
    await expect(button(boris, 'Выключить микрофон')).toBeVisible()
    await button(alice, 'Сведения о чате').click()
    await button(alice, 'Заблокировать').click()
    await button(alice, 'Заблокировать').click()
    for (const page of [alice, boris]) {
      await expect.poll(() => recording(page), { timeout: 14_000 }).toBe('off')
      await expect(button(page, 'Позвонить')).toHaveCount(0)
    }
  } finally { await context.close() }
})
