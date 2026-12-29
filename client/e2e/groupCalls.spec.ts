import { randomBytes } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { button, field, register } from './chat'
import { invitePair } from './invites'

test.skip(process.env.SIMPLECHAT_E2E_GROUP_CALLS !== '1', 'Requires isolated Calls + LiveKit with guests enabled')
test.skip(({ browserName }) => browserName !== 'chromium', 'Uses Chromium virtual devices')
test.use({
  launchOptions: { args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] },
})

type Probe = Window & { connections: RTCPeerConnection[] }

async function observe(page: Page) {
  await page.addInitScript(() => {
    const probe = window as unknown as Probe
    probe.connections = []
    const Peer = window.RTCPeerConnection
    window.RTCPeerConnection = class extends Peer {
      constructor(config?: RTCConfiguration) {
        super(config)
        probe.connections.push(this)
      }
    }
  })
}

async function streams(page: Page) {
  return page.evaluate(async () => {
    const peers = (window as unknown as Probe).connections.filter(peer => peer.connectionState === 'connected')
    let audio = 0, video = 0
    for (const peer of peers) {
      const stats = await peer.getStats()
      stats.forEach(sample => {
        if (sample.type !== 'inbound-rtp') return
        if (sample.kind === 'audio' && sample.packetsReceived > 5) audio++
        if (sample.kind === 'video' && sample.framesDecoded > 3) video++
      })
    }
    return { audio, video }
  })
}

async function withLink(page: Page, code: string) {
  try {
    const result = await page.goto('/call/' + code)
    expect(result?.headers()['referrer-policy']).toBe('no-referrer')
    expect(result?.headers()['cache-control']).toContain('no-store')
  } catch {
    throw new Error('Не удалось безопасно открыть ссылку звонка')
  }
}

async function approve(page: Page, name: string) {
  await button(page, 'Участники и приглашения').click()
  await button(page, 'Принять · ' + name).click()
  await expect(button(page, 'Принять · ' + name)).toHaveCount(0)
  await button(page, 'Вернуться к звонку').click()
}

test('Вход по ссылке, три реальных участника, отзыв ссылки и завершение', async ({ browser, page: host, baseURL }) => {
  test.setTimeout(150000)
  const [a, b] = invitePair('GCA', 'GCB')
  const suffix = randomBytes(5).toString('hex')
  const context = () => browser.newContext({ baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block',
    viewport: { width: 390, height: 750 } })
  const [user, anon] = await Promise.all([context(), context()])
  try {
    const [member, guest] = await Promise.all([user.newPage(), anon.newPage()])
    const all = [host, member, guest]
    await Promise.all(all.map(observe))
    // Realtime can be ready before the media gateway. Opening New Chat
    // should recheck availability without a tab reload or session change.
    await host.route('**/v1/calls/rooms/config', route => route.fulfill({ status: 503 }), { times: 1 })
    await Promise.all([register(host, a, 'host_' + suffix, 'Алиса'), register(member, b, 'other_' + suffix, 'Борис')])
    await button(host, 'Новый чат').click()
    await button(host, 'Создать звонок').click()
    await button(host, 'Включая гостей без аккаунта').click()
    const [created] = await Promise.all([
      host.waitForResponse(res => new URL(res.url()).pathname === '/v1/calls/rooms' && res.request().method() === 'POST'),
      button(host, 'Создать ссылку на звонок').click(),
    ])
    expect(created.ok()).toBe(true)
    const { code } = await created.json()
    expect(typeof code === 'string' && /^[a-f0-9]{64}$/.test(code)).toBe(true)
    await withLink(guest, code)
    await expect(guest.getByText('Звонок ещё не начался')).toBeVisible()
    await expect.poll(() => guest.evaluate(() => (window as unknown as Probe).connections.length)).toBe(0)
    await button(host, 'Включить микрофон').click()
    await button(host, 'Проверить камеру').click()
    await button(host, 'Начать звонок').click()
    await expect(host.getByTestId('room-gallery')).toBeVisible()
    await withLink(member, code)
    await button(member, 'Включить микрофон').click()
    await button(member, 'Запросить вход').click()
    await approve(host, 'Борис')
    await expect(member.getByTestId('room-gallery')).toBeVisible()
    await field(guest, 'Ваше имя').fill('Лена')
    await button(guest, 'Продолжить как гость').click()
    await button(guest, 'Включить микрофон').click()
    await button(guest, 'Запросить вход').click()
    await approve(host, 'Лена')
    await expect(guest.getByTestId('room-gallery')).toBeVisible()
    for (const peer of all) await expect.poll(async () => (await streams(peer)).audio, { timeout: 20000 }).toBeGreaterThanOrEqual(2)
    for (const peer of [member, guest]) await expect.poll(async () => (await streams(peer)).video).toBeGreaterThanOrEqual(1)
    await button(member, 'Свернуть звонок').click()
    await expect(button(member, 'Новый чат')).toBeVisible()
    await button(member, 'Развернуть групповой звонок').click()
    await button(host, 'Участники и приглашения').click()
    await button(host, 'Отозвать ссылку').click()
    await button(host, 'Отозвать ссылку').click()
    await expect(button(host, 'Создать ссылку')).toBeVisible()
    const late = await anon.newPage()
    await withLink(late, code)
    await expect(late.getByText('Звонок недоступен.')).toBeVisible()
    await expect(guest.getByTestId('room-gallery')).toBeVisible()
    await button(host, 'Завершить для всех').click()
    await button(host, 'Завершить для всех').click()
    for (const peer of all) {
      await expect(peer.getByTestId('room-gallery')).toHaveCount(0, { timeout: 18000 })
      await expect.poll(async () => peer.evaluate(() =>
        (window as unknown as Probe).connections.every(pc => pc.connectionState === 'closed'))).toBe(true)
    }
  } finally {
    await Promise.all([user.close(), anon.close()])
  }
})
