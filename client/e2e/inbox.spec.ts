import { randomBytes } from 'node:crypto'
import { expect, test, type WebSocketRoute } from '@playwright/test'
import { createGroup, field, register } from './chat'
import { invitePair } from './invites'

test('После 503 при сверке списка переподключение сохраняет историю и черновик', async ({ page }) => {
  const sockets: WebSocketRoute[] = []
  await page.routeWebSocket('**/v1/events*', socket => {
    socket.connectToServer()
    sockets.push(socket)
  })
  const [code] = invitePair('IA', 'IB')
  await register(page, code, 'inbox_' + randomBytes(6).toString('hex'), 'Анна')
  const chat = await createGroup(page, 'Сверка списка')
  const composer = field(page, 'Сообщение')
  const posted = page.waitForResponse(r => r.url().endsWith('/messages') && r.status() === 201)
  await composer.fill('Сообщение до переподключения')
  await composer.press('Enter')
  const { message_id: id } = await (await posted).json()
  const message = page.getByTestId('message-' + id)
  await expect(message).toBeVisible()
  await composer.fill('Черновик')
  await expect.poll(() => sockets.length).toBeGreaterThan(0)
  const first = sockets.length
  const list = (url: URL) => url.pathname === '/v1/chats'
  await page.route(list, route => route.fulfill({
    status: 503, json: { code: 'service_unavailable' },
  }))
  const failed = page.waitForResponse(r => list(new URL(r.url())) && r.status() === 503)
  await sockets.at(-1)!.close({ code: 1012 })
  await failed
  await expect(page).toHaveURL(chat)
  await expect(message).toBeVisible()
  await expect(composer).toHaveValue('Черновик')
  await expect.poll(() => sockets.length).toBeGreaterThan(first)

  await page.unroute(list)
  const restored = page.waitForResponse(r => list(new URL(r.url())) && r.ok())
  await sockets.at(-1)!.close({ code: 1012 })
  await restored
  await expect(page).toHaveURL(chat)
  await expect(message).toHaveCount(1)
  await expect(composer).toHaveValue('Черновик')
})
