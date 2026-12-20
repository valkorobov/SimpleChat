import { randomBytes } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { button, field, find, register } from './chat'
import { invitePair } from './invites'

// Headless browsers can keep every tab visible. Exercise the same visibility
// event as a real tab switch without interrupting the other account's network.
async function background(page: Page, hidden: boolean) {
  await page.evaluate(hidden => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: hidden ? 'hidden' : 'visible' })
    Object.defineProperty(document, 'hidden', { configurable: true, value: hidden })
    document.dispatchEvent(new Event('visibilitychange'))
  }, hidden)
}

test('Статус появляется после первого сообщения, учитывает вкладки и скрывается при блокировке', async ({
  page: alice, browser, baseURL,
}) => {
  const [a, b] = invitePair('AS', 'AT')
  const suffix = randomBytes(6).toString('hex')
  const peer = 'boris_' + suffix
  const context = await browser.newContext({
    baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block', viewport: { width: 390, height: 844 },
  })
  try {
    const boris = await context.newPage()
    await Promise.all([register(alice, a, 'alisa_' + suffix, 'Алиса'), register(boris, b, peer, 'Борис')])
    await button(alice, 'Новый чат').click()
    await find(alice, peer)
    await button(alice, 'Открыть чат').click()
    await expect(alice).toHaveURL(/\/chats\/[0-9a-f-]{36}$/)
    const chat = alice.url().split('/').pop()
    const row = (page: Page) => page.getByTestId('chat-row-' + chat)
    const dot = (page: Page) => page.getByTestId('online-' + chat)
    const header = alice.getByTestId('thread-subtitle')
    const info = alice.getByTestId('info-presence')
    const draft = field(alice, 'Сообщение')
    await expect(header).toHaveText('@' + peer)
    await expect(dot(alice)).toHaveCount(0)

    await draft.fill('Привет, Борис!')
    await button(alice, 'Отправить').click()
    await expect(header).toHaveText('Онлайн')
    await expect(button(alice, 'Борис')).toHaveAccessibleDescription('Онлайн')
    await expect(row(alice)).toHaveAccessibleName(/^Борис, Онлайн, /)
    await expect(dot(alice)).toBeVisible()
    await expect(dot(boris)).toBeVisible()
    await button(alice, 'Сведения о чате').click()
    await expect(info).toHaveText('Онлайн')
    await expect(alice.getByText('@' + peer, { exact: true })).toBeVisible()
    await button(alice, 'Закрыть').click()
    await draft.fill('Черновик')

    const tab = await context.newPage()
    let ping = false
    tab.on('websocket', socket => {
      if (new URL(socket.url()).searchParams.get('presence') !== '1') return
      socket.on('framereceived', ({ payload }) => {
        if (JSON.parse(payload.toString()).type === 'ping') ping = true
      })
    })
    await tab.goto('/chats')
    await expect(dot(tab)).toBeVisible()
    await boris.close()
    await expect.poll(() => ping, { timeout: 16_000 }).toBe(true)
    await expect(header).toHaveText('Онлайн')

    const requests: string[] = []
    alice.on('request', request => {
      const path = new URL(request.url()).pathname
      if (path === '/v1/presence' || path.endsWith('/messages')) requests.push(path)
    })
    await background(tab, true)
    await expect(header).toHaveText(/^Был в сети /)
    const position = await header.boundingBox()
    await expect(dot(alice)).toHaveCount(0)
    await expect(row(alice)).not.toHaveAccessibleName(/Онлайн/)
    await expect(header).toHaveText(/^Был в сети [2-9]\d* секунд[уы]? назад$/)
    expect(await header.boundingBox()).toEqual(position)
    expect(requests).toEqual(['/v1/presence'])
    await expect(draft).toHaveValue('Черновик')
    await alice.setViewportSize({ width: 320, height: 640 })
    await expect(header).toHaveText(/^Был в сети \d+ с назад$/)
    await expect(button(alice, 'Борис')).toHaveAccessibleDescription(/^Был в сети \d+ секунд/)
    expect(await header.evaluate(node => node.scrollWidth <= node.clientWidth + 1)).toBe(true)
    await alice.setViewportSize({ width: 1280, height: 800 })
    await background(tab, false)
    await expect(header).toHaveText('Онлайн')
    await expect(dot(tab)).toBeVisible()
    await row(tab).click()
    await expect(tab.getByTestId('thread-subtitle')).toHaveText('Онлайн')

    await button(alice, 'Сведения о чате').click()
    await button(alice, 'Заблокировать').click()
    await button(alice, 'Заблокировать').click()
    await expect(header).toHaveText('@' + peer)
    await expect(tab.getByTestId('thread-subtitle')).toHaveText('@alisa_' + suffix)
    await expect(dot(alice)).toHaveCount(0)
    await button(alice, 'Сведения о чате').click()
    await expect(button(alice, 'Разблокировать')).toBeVisible()
    await expect(info).toHaveCount(0)
    await button(alice, 'Разблокировать').click()
    await expect(header).toHaveText('Онлайн')
    await expect(tab.getByTestId('thread-subtitle')).toHaveText('Онлайн')
    await context.setOffline(true)
    await expect(tab.getByTestId('thread-subtitle')).toHaveText('@alisa_' + suffix)
    await context.setOffline(false)
    await expect(tab.getByTestId('thread-subtitle')).toHaveText('Онлайн')
    await tab.close()
    await expect(header).toHaveText(/^Был в сети /)

    // Keep the real authorization and server clock. Age the single visible
    // visit to exercise wider captions without waiting for days.
    await alice.setViewportSize({ width: 320, height: 640 })
    let age = 22 * 60
    await alice.route(url => url.pathname === '/v1/presence', async route => {
      const response = await route.fetch()
      const snapshot = await response.json()
      expect(snapshot.items).toMatchObject([{ chat_id: chat, online: false }])
      snapshot.items[0].last_seen_at = new Date(Date.parse(snapshot.server_time) - age * 1000).toISOString()
      await route.fulfill({ response, json: snapshot })
    })
    for (const [seconds, text] of [[22 * 60, '22 мин'], [1234 * 86400, '1234 сут.']] as const) {
      age = seconds
      await alice.reload()
      await expect(header).toHaveText('Был в сети ' + text + ' назад')
      expect(await header.evaluate(node => node.scrollWidth <= node.clientWidth + 1)).toBe(true)
    }
  } finally { await context.close() }
})
