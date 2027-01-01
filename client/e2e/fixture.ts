import { once } from 'node:events'
import type { Page, WebSocketRoute } from '@playwright/test'
import { button, field } from './chat'

// Serve the existing synthetic chats behind the web export. Each page owns
// its fixture so a test can delay or reject one route without affecting others.
export async function prepareFixture(page: Page) {
  const { createFixture } = await import('../tests/redesign/fixtures.mjs')
  const server = createFixture(undefined, true, true, true, true, false, true)
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  page.once('close', () => server.close())
  const address = server.address()
  if (!address || typeof address === 'string') throw new Error('Missing fixture port')
  const origin = 'http://127.0.0.1:' + address.port
  let signedIn = false
  let connection: WebSocketRoute | undefined
  await page.routeWebSocket('**/v1/events*', socket => {
    connection = socket
    socket.onMessage(() => socket.send(JSON.stringify({ v: 1, type: 'ready' })))
  })
  await page.route('**/v1/**', async route => {
    const request = route.request()
    const { pathname, search } = new URL(request.url())
    if (!signedIn && ['/v1/sessions/current', '/v1/sessions/refresh'].includes(pathname)) {
      return route.fulfill({ status: 401, json: { code: 'invalid_session' } })
    }
    // A background chat refresh can overlap page teardown. Read its body
    // independently of the browser request context, which may already be disposed.
    const response = await fetch(origin + pathname + search, {
      method: request.method(),
      body: request.postData(),
      headers: { authorization: 'Bearer fixture-access', 'x-membership-id': request.headers()['x-membership-id'] ?? '' },
    })
    if (pathname === '/v1/sessions' && request.method() === 'POST' && response.ok) signedIn = true
    await route.fulfill({ status: response.status, contentType: response.headers.get('content-type') ?? undefined,
      body: Buffer.from(await response.arrayBuffer()) })
  })
  await page.goto('/')
  await button(page, 'Войти').waitFor()
  return (event: object) => {
    if (!connection) throw new Error('Missing fixture connection')
    connection.send(JSON.stringify({ v: 1, ...event }))
  }
}

export async function openFixture(page: Page) {
  const notify = await prepareFixture(page)
  await field(page, 'Логин').fill('usermobile')
  await field(page, 'Пароль').fill('local-qa-test-only')
  await button(page, 'Войти').click()
  await button(page, 'Новый чат').waitFor()
  return notify
}
