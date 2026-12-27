import { randomBytes } from 'node:crypto'
import { expect, test, type Browser, type Page } from '@playwright/test'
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
    version?: number
    legacy?: boolean
    peerLeft?: boolean
    stoppedBeforeRestart?: boolean
    effect?: Worker
    processed?: number
    rawAfterBlur?: number
    picks?: number
    display?: MediaStreamTrack
    delayPicker?: boolean
    finishPicker?: () => void
  }
}

// Keep the real WebRTC engine, fake only the capture devices. Observe
// packet counts and track state independently of the application's call UI.
async function observe(page: Page) {
  await page.addInitScript(() => {
    const probe = (window as unknown as Probe).voice = { rounds: 0, sockets: 0 } as Probe['voice']
    window.WebSocket = new Proxy(WebSocket, {
      construct(target, args) {
        if (probe.legacy && new URL(args[0]).pathname === '/v1/calls/signal') {
          args[0] = args[0].split('?')[0]
        }
        const ws = Reflect.construct(target, args) as WebSocket
        if (new URL(ws.url).pathname === '/v1/calls/signal') {
          probe.sockets++
          probe.signal = ws
          ws.addEventListener('message', event => {
            const message = JSON.parse(event.data)
            if (message.type === 'peer_left') probe.peerLeft = true
            if (message.type === 'start') {
              if (probe.peerLeft) probe.stoppedBeforeRestart = probe.display?.readyState === 'ended'
              probe.rounds++
              probe.version = message.media_version ?? 1
            }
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

// A deterministic, silent source with four distinguishable corners avoids
// capturing any real desktop content. The encoder, transport, decoder,
// camera, segmentation worker and model remain the production ones.
async function installVideoProbes(page: Page) {
  await page.addInitScript(() => {
    const probe = () => (window as unknown as Probe).voice
    const cameras = new WeakSet<MediaStreamTrack>()
    const clone = MediaStreamTrack.prototype.clone
    MediaStreamTrack.prototype.clone = function() {
      const copy = clone.call(this)
      if (this === probe().camera || cameras.has(this)) cameras.add(copy)
      return copy
    }
    const replace = RTCRtpSender.prototype.replaceTrack
    RTCRtpSender.prototype.replaceTrack = function(track) {
      if (track && (track === probe().camera || cameras.has(track)) && probe().rawAfterBlur != null) {
        probe().rawAfterBlur!++
      }
      return replace.call(this, track)
    }
    window.Worker = new Proxy(Worker, {
      construct(target, args) {
        const worker = Reflect.construct(target, args) as Worker
        if (String(args[0]).endsWith('/call-effects/blur.js')) {
          const state = probe()
          state.effect = worker
          state.processed = 0
          worker.addEventListener('message', event => {
            if (event.data instanceof ImageBitmap) state.processed!++
          })
        }
        return worker
      },
    })
    navigator.mediaDevices.getDisplayMedia = async options => {
      if (options?.audio !== false || !options?.video) throw Error('Expected only video')
      const state = probe()
      state.picks = (state.picks ?? 0) + 1
      if (state.delayPicker) {
        state.display = undefined
        await new Promise<void>(resolve => { state.finishPicker = resolve })
      }
      const canvas = document.createElement('canvas')
      canvas.width = 960
      canvas.height = 720
      const context = canvas.getContext('2d')!
      const stream = canvas.captureStream(15)
      const track = state.display = stream.getVideoTracks()[0]
      let frame = 0
      function draw() {
        if (track.readyState !== 'live') return
        context.fillStyle = '#13263d'
        context.fillRect(0, 0, canvas.width, canvas.height)
        const colors = ['#fa3030', '#30eb30', '#3030fa', '#fdf327']
        colors.forEach((value, i) => {
          context.fillStyle = value
          context.fillRect(i % 2 * 800, Math.floor(i / 2) * 560, 160, 160)
        })
        context.fillStyle = 'white'
        context.font = '56px sans-serif'
        context.fillText('SimpleChat · ' + frame++, 268, 384)
        setTimeout(draw, 70)
      }
      draw()
      return stream
    }
  })
}

async function liveVideo(pair: string, alice: Page, browser: Browser, baseURL: string | undefined,
  run: (boris: Page) => Promise<void>) {
  test.skip(process.env.SIMPLECHAT_E2E_CALL_MEDIA_V2 !== '1', 'Requires the media v2 pilot')
  test.setTimeout(110_000)
  const [a, b] = invitePair(pair + 'A', pair + 'B')
  const suffix = randomBytes(6).toString('hex')
  const username = 'vboris_' + suffix
  const viewport = { width: 320, height: 640 }
  await alice.setViewportSize(viewport)
  const context = await browser.newContext({ baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block', viewport })
  try {
    const boris = await context.newPage()
    await Promise.all([observe(alice), observe(boris), installVideoProbes(alice)])
    await Promise.all([register(alice, a, 'valice_' + suffix, 'Алиса'), register(boris, b, username, 'Борис')])
    await button(alice, 'Новый чат').click()
    await find(alice, username)
    await button(alice, 'Открыть чат').click()
    await field(alice, 'Сообщение').fill('Включим камеры?')
    await button(alice, 'Отправить').click()
    await button(alice, 'Видеозвонок').click()
    await button(boris, 'Ответить с видео').click()
    await Promise.all([expectPicture(alice), expectPicture(boris)])
    for (const page of [alice, boris]) {
      expect(await page.evaluate(() => (window as unknown as Probe).voice.version)).toBe(2)
      const route = process.env.SIMPLECHAT_E2E_CALL_ROUTE
      if (route) expect((await receiving(page))?.route).toBe(route)
    }
    await run(boris)
    for (const page of [alice, boris]) {
      await expect.poll(() => recording(page)).toBe('off')
      await expect(page.getByTestId('call-mini')).toHaveCount(0)
      await expect(page.getByTestId('call-remote')).toHaveCount(0)
    }
  } finally { await context.close() }
}

async function soundContinues(...pages: Page[]) {
  await Promise.all(pages.map(async page => {
    await expect.poll(async () => (await receiving(page))?.packets).toBeGreaterThan(0)
    const previous = (await receiving(page))!.packets
    await expect.poll(async () => (await receiving(page))?.packets).toBeGreaterThan(previous)
    expect((await video(page)).microphones).toBe(1)
  }))
}

async function encoding(page: Page) {
  return page.evaluate(async () => {
    const peer = (window as unknown as Probe).voice.peer!
    const sender = peer.getSenders().find(sender => sender.track?.kind === 'video')
    const row = [...(await peer.getStats()).values()].find(row => row.type === 'outbound-rtp' && row.kind === 'video')
    return { cap: sender?.getParameters().encodings[0]?.maxBitrate, height: row?.frameHeight as number,
      frames: Number(row?.framesEncoded ?? 0), bytes: Number(row?.bytesSent ?? 0) }
  })
}

test('Видео v2, мини-окно, чат, связь, пределы в обе стороны и размытие', async ({
  page: alice, browser, baseURL,
}) => liveVideo('VM', alice, browser, baseURL, async boris => {
  const hold = Number(process.env.SIMPLECHAT_E2E_MINI_HOLD_SECONDS ?? 0)
  if (!Number.isSafeInteger(hold) || hold < 0) throw Error('Invalid SIMPLECHAT_E2E_MINI_HOLD_SECONDS')
  test.setTimeout(110_000 + hold * 1000)
  await button(alice, 'Свернуть').click()
  const mini = alice.getByTestId('call-mini')
  await expect(mini).toBeInViewport({ ratio: .99 })
  await expectPicture(alice)
  await expect(alice.getByTestId('video-call')).toHaveCount(0)
  const move = button(alice, 'Переместить мини-окно')
  const before = (await move.boundingBox())!
  await move.press('Enter')
  await expect.poll(async () => (await move.boundingBox())!.y).not.toBe(before.y)
  await field(alice, 'Сообщение').fill('Я на связи')
  await button(alice, 'Отправить').click()
  await expect(alice.getByTestId('message-history').getByText('Я на связи')).toBeVisible()
  await alice.setViewportSize({ width: 320, height: 396 })
  await expect(mini).toBeInViewport({ ratio: .99 })
  await expect(button(alice, 'Завершить звонок')).toBeInViewport({ ratio: .99 })
  await button(alice, 'Выключить микрофон').click()
  await expect.poll(() => recording(alice)).toBe('muted')
  await button(alice, 'Включить микрофон').click()
  await alice.setViewportSize({ width: 320, height: 640 })
  if (hold) {
    const started = Date.now()
    const peers = [alice, boris]
    while (Date.now() - started < hold * 1000) {
      const previous = await Promise.all(peers.map(video))
      await new Promise(resolve => setTimeout(resolve, Math.min(60_000, hold * 1000 - (Date.now() - started))))
      await expect(mini).toBeInViewport({ ratio: .99 })
      await soundContinues(...peers)
      for (const [index, page] of peers.entries()) {
        await expect.poll(async () => (await video(page)).decoded).toBeGreaterThan(previous[index].decoded)
        expect(await receiving(page)).toMatchObject({ sockets: 1, rounds: 1 })
      }
      await button(alice, 'Развернуть').click()
      await expectPicture(alice)
      await button(alice, 'Свернуть').click()
    }
  }
  await button(alice, 'Развернуть').click()
  await expectPicture(alice)
  await soundContinues(alice, boris)

  await button(alice, 'Ещё').click()
  await button(alice, 'Соединение').click()
  const stats = alice.getByTestId('call-statistics')
  await expect(stats).toContainText(/Напрямую|Через TURN/)
  await expect(stats).toContainText(/\d+ × \d+/)
  await expect(stats).toContainText(/\d+ кбит\/с/)
  await button(alice, 'Назад').click()
  await button(alice, 'Качество видео').click()
  await button(alice, 'До 360p').click()
  await expect.poll(async () => (await encoding(alice)).cap).toBe(360000)
  await button(alice, 'Назад').click()
  await button(alice, 'Экономия трафика').click()
  await button(alice, 'Всегда').click()
  for (const page of [alice, boris]) {
    await expect.poll(async () => (await encoding(page)).cap).toBe(360000)
    await expect.poll(async () => (await encoding(page)).height).toBeLessThanOrEqual(360)
  }
  await button(alice, 'Выкл.').click()
  await expect.poll(async () => (await encoding(boris)).cap).toBeGreaterThan(360000)
  expect((await encoding(alice)).cap).toBe(360000)
  await button(alice, 'Назад').click()

  await alice.evaluate(() => { (window as unknown as Probe).voice.rawAfterBlur = 0 })
  await button(alice, 'Размыть фон').click()
  await button(alice, 'Закрыть').click()
  await expect.poll(() => alice.evaluate(() => (window as unknown as Probe).voice.processed ?? 0),
    { timeout: 15_000 }).toBeGreaterThan(2)
  await expectPicture(boris)
  await alice.evaluate(() => (window as unknown as Probe).voice.effect!.dispatchEvent(new ErrorEvent('error')))
  await expect.poll(async () => (await video(alice)).sending).toBe(false)
  expect(await alice.evaluate(() => (window as unknown as Probe).voice.rawAfterBlur)).toBe(0)
  await expect(boris.getByTestId('call-remote')).toHaveCount(0)
  await soundContinues(alice, boris)
  await button(alice, 'Свернуть').click()
  await button(alice, 'Завершить звонок').click()
}))

async function askForDisplay(alice: Page) {
  await button(alice, 'Ещё').click()
  await button(alice, 'Показать экран').click()
  await button(alice, 'Запросить просмотр').click()
}

async function screenState(page: Page) {
  return page.evaluate(() => {
    const probe = (window as unknown as Probe).voice
    return { picks: probe.picks ?? 0, live: probe.display?.readyState === 'live',
      stopped: probe.display?.readyState === 'ended', picker: !!probe.finishPicker }
  })
}

test('Видео v2, отказ, согласие, показ экрана, отзыв и поздний выбор после отбоя', async ({
  page: alice, browser, baseURL,
}) => liveVideo('VS', alice, browser, baseURL, async boris => {
  await askForDisplay(alice)
  await expect(button(boris, 'Отказаться')).toBeVisible()
  await expect.poll(async () => (await video(alice)).sending).toBe(false)
  expect((await video(alice)).camera).toBe(false)
  const before = await encoding(alice)
  await soundContinues(alice, boris)
  expect((await encoding(alice)).frames).toBe(before.frames)
  expect((await screenState(alice)).picks).toBe(0)
  await button(boris, 'Отказаться').click()
  await expect(button(alice, 'Включить камеру')).toBeVisible()

  await askForDisplay(alice)
  await button(boris, 'Смотреть экран').click()
  await expect(button(alice, 'Выбрать экран')).toBeVisible()
  expect((await screenState(alice)).picks).toBe(0)
  await button(alice, 'Выбрать экран').click()
  await expectPicture(boris)
  await expect(button(boris, 'Прекратить просмотр')).toBeVisible()
  await expect(button(boris, 'Картинка в картинке')).toHaveCount(0)
  await expect(button(boris, 'Переместить своё видео')).toHaveCount(0)
  await expect.poll(() => boris.getByTestId('call-remote').evaluate((player: HTMLVideoElement) => {
    const canvas = document.createElement('canvas')
    canvas.width = 96
    canvas.height = 72
    const ctx = canvas.getContext('2d')!
    ctx.drawImage(player, 0, 0, 96, 72)
    return [[8, 8], [88, 8], [8, 64], [88, 64]].map(([x, y]) =>
      [...ctx.getImageData(x, y, 1, 1).data].slice(0, 3).map(v => Number(v > 135)).join(''))
  })).toEqual(['100', '010', '001', '110'])
  await soundContinues(alice, boris)
  await button(boris, 'Прекратить просмотр').click()
  await expect.poll(async () => (await screenState(alice)).stopped).toBe(true)
  await expect(boris.getByTestId('call-remote')).toHaveCount(0)
  await askForDisplay(alice)
  await button(boris, 'Смотреть экран').click()
  await button(alice, 'Выбрать экран').click()
  await expectPicture(boris)
  await alice.evaluate(() => (window as unknown as Probe).voice.signal!.close())
  await expect.poll(async () => (await screenState(alice)).stopped).toBe(true)
  await expect.poll(async () => (await video(alice)).rounds).toBeGreaterThan(1)
  await soundContinues(alice, boris)
  await expect(button(alice, 'Выбрать экран')).toHaveCount(0)
  await expect(boris.getByTestId('call-remote')).toHaveCount(0)

  await alice.evaluate(() => { (window as unknown as Probe).voice.delayPicker = true })
  await askForDisplay(alice)
  await button(boris, 'Смотреть экран').click()
  await button(alice, 'Выбрать экран').click()
  await expect.poll(async () => (await screenState(alice)).picker).toBe(true)
  await button(alice, 'Завершить звонок').click()
  await expect.poll(() => recording(alice)).toBe('off')
  await alice.evaluate(() => (window as unknown as Probe).voice.finishPicker!())
  await expect.poll(() => screenState(alice)).toMatchObject({ picks: 3, stopped: true })
}))

test('Видео v2, разрыв связи зрителя и возврат к протоколу без показа экрана', async ({
  page: alice, browser, baseURL,
}) => liveVideo('VL', alice, browser, baseURL, async boris => {
  await askForDisplay(alice)
  await button(boris, 'Смотреть экран').click()
  await button(alice, 'Выбрать экран').click()
  await expectPicture(boris)
  // Only the viewer loses signaling. Its replacement advertises the same
  // capabilities as build 7, while the sender keeps its original socket.
  await boris.evaluate(() => {
    const probe = (window as unknown as Probe).voice
    probe.legacy = true
    probe.signal!.close()
  })
  await expect.poll(() => alice.evaluate(() => (window as unknown as Probe).voice.stoppedBeforeRestart)).toBe(true)
  for (const page of [alice, boris]) {
    await expect.poll(() => page.evaluate(() => (window as unknown as Probe).voice.version)).toBe(1)
  }
  await soundContinues(alice, boris)
  await expect(boris.getByTestId('call-remote')).toHaveCount(0)
  await button(alice, 'Ещё').click()
  await expect(button(alice, 'Показать экран')).toHaveCount(0)
  await button(alice, 'Экономия трафика').click()
  await button(alice, 'Всегда').click()
  await expect(alice.getByText('Экономия только при отправке.', { exact: false })).toBeVisible()
  await button(alice, 'Закрыть').click()
  await button(alice, 'Включить камеру').click()
  await expectPicture(boris)
  await expect.poll(async () => (await encoding(alice)).cap).toBe(360000)
  await expect.poll(async () => (await encoding(boris)).cap).toBeGreaterThan(360000)
  await soundContinues(alice, boris)
  await button(alice, 'Завершить звонок').click()
}))

test('Видео v2, системная картинка в картинке, смена источника и отбой', async ({
  page: alice, browser, baseURL,
}) => liveVideo('VP', alice, browser, baseURL, async boris => {
  const view = boris.getByTestId('call-remote')
  const pip = button(boris, 'Картинка в картинке')
  const closed = () => boris.evaluate(() => document.pictureInPictureElement === null)
  async function enter() {
    await expectPicture(boris)
    const player = await view.elementHandle()
    await pip.click()
    await expect.poll(() => player.evaluate(element =>
      document.pictureInPictureElement === element && element.isConnected &&
      element instanceof HTMLVideoElement && !element.paused && !!element.srcObject)).toBe(true)
    await expect(boris.getByTestId('call-mini')).toHaveCount(0)
    await expect(boris.getByTestId('call-bar')).toBeVisible()
    return player
  }

  // Force one permission failure. All subsequent requests use Chromium's
  // native Picture-in-Picture API and its actual enter/leave events.
  await view.evaluate((player: HTMLVideoElement) => {
    player.requestPictureInPicture = async () => {
      Reflect.deleteProperty(player, 'requestPictureInPicture')
      throw new DOMException('Denied', 'NotAllowedError')
    }
  })
  await pip.click()
  await expect(boris.getByText('Браузер не открыл отдельное окно.')).toBeVisible()
  expect(await closed()).toBe(true)
  const first = await enter()
  await soundContinues(alice, boris)
  await boris.evaluate(() => document.exitPictureInPicture())
  await expect.poll(closed).toBe(true)
  await expectPicture(boris)
  expect(await first.evaluate(el => el === document.querySelector('[data-testid="call-remote"]'))).toBe(true)

  await enter()
  await askForDisplay(alice)
  await expect.poll(closed).toBe(true)
  await button(boris, 'Отказаться').click()
  await button(alice, 'Включить камеру').click()
  await enter()
  await button(alice, 'Завершить звонок').click()
  await expect.poll(closed).toBe(true)
}))

test('Видео v2, защита настроек и отзыв до выбора источника', async ({
  page: alice, browser, baseURL,
}) => liveVideo('VSF', alice, browser, baseURL, async boris => {
  await askForDisplay(alice)
  await button(boris, 'Смотреть экран').click()
  await expect(button(alice, 'Выбрать экран')).toBeVisible()
  await button(boris, 'Прекратить просмотр').click()
  await expect(button(alice, 'Выбрать экран')).toHaveCount(0)
  expect((await screenState(alice)).picks).toBe(0)
  await askForDisplay(alice)
  await button(boris, 'Смотреть экран').click()
  await button(alice, 'Выбрать экран').click()
  await expectPicture(boris)
  await button(alice, 'Свернуть').click()
  await alice.setViewportSize({ width: 1120, height: 720 })
  await expect(alice.getByTestId('call-mini')).toBeVisible()
  await button(alice, 'Настройки').click()
  await expect.poll(async () => (await screenState(alice)).stopped).toBe(true)
  await expect(boris.getByTestId('call-remote')).toHaveCount(0)
  const dialog = alice.getByRole('dialog')
  await dialog.getByRole('button', { name: 'Выключить микрофон' }).click()
  await expect.poll(() => recording(alice)).toBe('muted')
  await dialog.getByRole('button', { name: 'Включить микрофон' }).click()
  await dialog.getByRole('button', { name: 'Ещё', exact: true }).click()
  await expect(button(alice, 'Показать экран')).toHaveCount(0)
  await alice.keyboard.press('Escape')
  await soundContinues(alice, boris)
  await dialog.getByRole('button', { name: 'Завершить звонок' }).click()
}))
