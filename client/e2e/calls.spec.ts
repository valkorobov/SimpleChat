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
  voice: {
    peer?: RTCPeerConnection
    microphone?: MediaStreamTrack
    camera?: MediaStreamTrack
    signal?: WebSocket
    rounds: number
    sockets: number
  }
}

// Keep the real WebRTC engine, fake only the capture devices. Observe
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
      if (constraints?.audio) probe.microphone = stream.getAudioTracks()[0]
      if (constraints?.video) probe.camera = stream.getVideoTracks()[0]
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
    if (process.env.SIMPLECHAT_E2E_VIDEO_CALLS === '0') {
      await expect(button(alice, 'Позвонить')).toBeVisible()
      await expect(button(alice, 'Видеозвонок')).toHaveCount(0)
    }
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
      if (process.env.SIMPLECHAT_E2E_VIDEO_CALLS === '0') {
        await expect(button(page, 'Включить камеру')).toHaveCount(0)
        expect(await page.evaluate(() => (window as unknown as Probe).voice.peer!.getTransceivers()
          .map(t => t.receiver.track.kind))).toEqual(['audio'])
      }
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

async function video(page: Page) {
  return page.evaluate(async () => {
    const { peer, camera, rounds } = (window as unknown as Probe).voice
    const stats = await peer?.getStats()
    const rows = stats ? [...stats.values()] : []
    const incoming = rows.find(row => row.type === 'inbound-rtp' && row.kind === 'video')
    const senders = peer?.getSenders() ?? []
    return {
      camera: camera?.readyState === 'live',
      sending: senders.some(sender => sender.track?.kind === 'video' && sender.track.readyState === 'live'),
      microphones: senders.filter(sender => sender.track?.kind === 'audio').length,
      decoded: Number(incoming?.framesDecoded ?? 0),
      rounds,
    }
  })
}

async function expectPicture(page: Page) {
  const view = page.getByTestId('call-remote')
  await expect(view).toBeVisible({ timeout: 15_000 })
  await expect.poll(() => view.evaluate((player: HTMLVideoElement) =>
    player.muted && player.playsInline && !player.paused && player.videoWidth > 0)).toBe(true)
  const frames = (await video(page)).decoded
  await expect.poll(async () => (await video(page)).decoded).toBeGreaterThan(frames + 2)
}

test('Видеозвонок, ответ голосом, согласие, две камеры и возврат к звуку', async ({
  page: alice, browser, baseURL,
}, testInfo) => {
  test.skip(process.env.SIMPLECHAT_E2E_VIDEO_CALLS !== '1', 'Requires video-enabled accounts')
  const hold = Number(process.env.SIMPLECHAT_E2E_CALL_HOLD_SECONDS ?? 0)
  if (!Number.isSafeInteger(hold) || hold < 0) throw Error('Invalid SIMPLECHAT_E2E_CALL_HOLD_SECONDS')
  testInfo.setTimeout(95_000 + hold * 1000)
  const [a, b] = invitePair('VA', 'VB')
  const suffix = randomBytes(6).toString('hex')
  const username = 'vboris_' + suffix
  const context = await browser.newContext({
    baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block', viewport: { width: 320, height: 640 },
  })
  try {
    const boris = await context.newPage()
    const peers = [alice, boris]
    await Promise.all(peers.map(observe))
    await Promise.all([register(alice, a, 'valice_' + suffix, 'Алиса'), register(boris, b, username, 'Борис')])
    await button(alice, 'Новый чат').click()
    await find(alice, username)
    await button(alice, 'Открыть чат').click()
    await field(alice, 'Сообщение').waitFor()
    await expect(button(alice, 'Видеозвонок')).toHaveCount(0)
    await field(alice, 'Сообщение').fill('Включим камеры?')
    await button(alice, 'Отправить').click()
    const other = await context.newPage()
    await observe(other)
    await other.goto('/chats')
    await button(other, 'Новый чат').waitFor()

    await button(alice, 'Видеозвонок').click()
    await expect(alice.getByTestId('call-preview')).toBeVisible()
    await expect(button(other, 'Ответить с видео')).toBeVisible()
    await expect(button(boris, 'Ответить с видео')).toBeVisible()
    expect(await video(alice)).toMatchObject({ camera: true, sending: false })
    expect((await video(boris)).camera).toBe(false)
    await button(boris, 'Ответить голосом').click()
    await expect(button(other, 'Ответить с видео')).toHaveCount(0)
    for (const page of peers) {
      await expect(button(page, 'Включить камеру')).toBeVisible({ timeout: 20_000 })
      await expect.poll(async () => (await receiving(page))?.route).toMatch(/^(direct|relay)$/)
      expect(await video(page)).toMatchObject({ camera: false, sending: false, decoded: 0, microphones: 1 })
    }
    const before = await Promise.all(peers.map(receiving))

    // Declining the first request must not prejudice the next decision.
    await button(boris, 'Включить камеру').click()
    await expect(button(alice, 'Показать видео')).toBeVisible()
    expect((await video(boris)).sending).toBe(false)
    expect((await video(alice)).decoded).toBe(0)
    await button(alice, 'Остаться на аудио').click()
    await expect.poll(async () => (await video(boris)).camera).toBe(false)
    await button(boris, 'Включить камеру').click()
    await button(alice, 'Показать видео').click()
    await expectPicture(alice)
    expect(await video(alice)).toMatchObject({ camera: false, sending: false })
    await button(alice, 'Включить камеру').click()
    await expectPicture(boris)
    const preview = button(boris, 'Переместить своё видео')
    const initial = await preview.boundingBox()
    await preview.click()
    await expect.poll(async () => (await preview.boundingBox())?.y).not.toBe(initial?.y)
    const bottom = (await preview.boundingBox())!
    await boris.mouse.move(bottom.x + bottom.width / 2, bottom.y + bottom.height / 2)
    await boris.mouse.down()
    await boris.mouse.move(30, 95, { steps: 10 })
    await boris.mouse.up()
    await expect.poll(async () => (await preview.boundingBox())?.x).toBeLessThan(bottom.x)
    await boris.setViewportSize({ width: 640, height: 320 })
    await expect(preview).toBeInViewport({ ratio: .99 })
    await expect(button(boris, 'Завершить звонок')).toBeInViewport({ ratio: .99 })
    await boris.setViewportSize({ width: 320, height: 640 })
    await button(boris, 'Выключить микрофон').click()
    await expect.poll(() => recording(boris)).toBe('muted')
    await button(boris, 'Включить микрофон').click()
    if (hold) await new Promise(resolve => setTimeout(resolve, hold * 1000))
    for (const [i, page] of peers.entries()) {
      const current = await receiving(page)
      if (process.env.SIMPLECHAT_E2E_CALL_ROUTE) expect(current?.route).toBe(process.env.SIMPLECHAT_E2E_CALL_ROUTE)
      expect(current?.packets).toBeGreaterThan(before[i]!.packets)
      expect(await video(page)).toMatchObject({ sending: true, microphones: 1, rounds: 1 })
    }

    // On a long relayed call both ICE configurations need fresh credentials
    // even though only one of the signaling sockets is going to reconnect.
    const refresh = hold >= 3600 && process.env.SIMPLECHAT_E2E_CALL_ROUTE === 'relay'
      ? peers.map(page => page.waitForResponse(response => response.ok() &&
        new URL(response.url()).pathname.endsWith('/ticket'))) : []
    await alice.evaluate(() => (window as unknown as Probe).voice.signal!.close())
    await Promise.all(refresh)
    for (const page of peers) {
      await expect.poll(async () => (await video(page)).rounds).toBeGreaterThanOrEqual(2)
      await expectPicture(page)
      const current = await receiving(page)
      if (process.env.SIMPLECHAT_E2E_CALL_ROUTE) expect(current?.route).toBe(process.env.SIMPLECHAT_E2E_CALL_ROUTE)
    }
    await button(alice, 'Выключить камеру').click()
    await expect(boris.getByTestId('call-remote')).toHaveCount(0)
    await button(boris, 'Выключить камеру').click()
    for (const page of peers) {
      await expect(page.getByTestId('video-call')).toHaveCount(0)
      expect(await video(page)).toMatchObject({ camera: false, sending: false, microphones: 1 })
      const audio = (await receiving(page))!.packets
      await expect.poll(async () => (await receiving(page))?.packets).toBeGreaterThan(audio)
    }
    await button(alice, 'Завершить звонок').click()
    await expect.poll(() => recording(boris)).toBe('off')

    // Explicit video answer on one tab leaves the other tab's devices untouched.
    await button(alice, 'Видеозвонок').click()
    await button(boris, 'Ответить с видео').click()
    await Promise.all(peers.map(expectPicture))
    expect(await recording(other)).toBe('off')
    expect((await video(other)).camera).toBe(false)
    // Headless Chromium keeps every page visible. Exercise the real visibility
    // handler and ensure that returning does not restart the camera.
    await alice.evaluate(() => {
      Object.defineProperty(document, 'hidden', { value: true, configurable: true })
      document.dispatchEvent(new Event('visibilitychange'))
      Reflect.deleteProperty(document, 'hidden')
      document.dispatchEvent(new Event('visibilitychange'))
    })
    await expect(boris.getByTestId('call-remote')).toHaveCount(0)
    expect(await video(alice)).toMatchObject({ camera: false, sending: false })
    await expectPicture(alice)
    await button(boris, 'Завершить звонок').click()
    for (const page of peers) {
      await expect.poll(() => recording(page)).toBe('off')
      expect((await video(page)).camera).toBe(false)
    }

    await alice.evaluate(() => {
      const get = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices)
      navigator.mediaDevices.getUserMedia = async constraints => {
        if (!constraints?.video) return get(constraints)
        navigator.mediaDevices.getUserMedia = get
        throw new DOMException('Denied', 'NotAllowedError')
      }
    })
    await button(alice, 'Видеозвонок').click()
    await expect(button(alice, 'Позвонить голосом')).toBeVisible()
    await expect(button(boris, 'Ответить с видео')).toHaveCount(0)
    expect(await recording(alice)).toBe('off')
    await button(alice, 'Позвонить голосом').click()
    await button(boris, 'Принять').click()
    await expect(button(alice, 'Включить камеру')).toBeVisible()
    await button(alice, 'Завершить звонок').click()
    await expect.poll(() => recording(boris)).toBe('off')

    // An audio-only build has no capability header, even if a different tab
    // of this same account supports video. Neither peer should add video.
    await boris.route('**/v1/calls/*/accept', route => {
      const headers = route.request().headers()
      delete headers['x-call-video']
      return route.continue({ headers })
    })
    await button(alice, 'Видеозвонок').click()
    await button(boris, 'Ответить голосом').click()
    for (const page of peers) {
      await expect.poll(async () => (await receiving(page))?.route).toMatch(/^(direct|relay)$/)
      await expect(button(page, 'Включить камеру')).toHaveCount(0)
      expect((await video(page)).camera).toBe(false)
      expect(await page.evaluate(() => (window as unknown as Probe).voice.peer!.getTransceivers()
        .map(t => t.receiver.track.kind))).toEqual(['audio'])
    }
    await button(alice, 'Завершить звонок').click()
  } finally { await context.close() }
})
