import { randomBytes } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { expect, test, type Page } from '@playwright/test'
import { button, createGroup, field, invite, join, register } from './chat'
import { invitePair } from './invites'

async function attach(page: Page, name: string, mimeType: string, buffer: Buffer) {
  const [picker] = await Promise.all([page.waitForEvent('filechooser'), button(page, 'Прикрепить файл').click()])
  await picker.setFiles({ name, mimeType, buffer })
}

test('Отмена загрузки, восстановление проверки фото и отзыв доступа при открытом просмотре', async ({
  page: owner, browser, baseURL,
}) => {
  test.setTimeout(90_000)
  const [a, b] = invitePair('AE', 'AF')
  const reader = await browser.newPage({ baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block',
    viewport: { width: 390, height: 844 } })
  const suffix = randomBytes(6).toString('hex')
  const username = 'reader_' + suffix
  const group = 'Мастерская'
  try {
    const [, sessionId] = await Promise.all([
      register(owner, a, 'author_' + suffix, 'Нина'), register(reader, b, username, 'Лев'),
    ])
    const url = await createGroup(owner, group)
    await invite(owner, username)
    await join(reader, url, group)
    await owner.bringToFront()
    await button(owner, 'Закрыть').click()

    // Pause the PUT after receiving a grant. Removing the upload must issue
    // DELETE for that exact grant without discarding the user's caption.
    let grant = ''
    let release!: () => void
    const held = new Promise<void>(resolve => { release = resolve })
    await owner.route('**/incoming/**', async route => {
      grant = new URL(route.request().url()).pathname.split('/').pop()!
      await held
      await route.abort().catch(() => {})
    }, { times: 1 })
    const caption = 'Вид с террасы'
    try {
      await attach(owner, 'session.data', 'application/x-local-data', Buffer.from(suffix))
      await expect(owner.getByRole('progressbar', { name: 'Загрузка' })).toBeVisible()
      await expect.poll(() => grant).toMatch(/^[a-f0-9-]{36}$/)
      await field(owner, 'Подпись').fill(caption)
      await expect(button(owner, 'Отправить')).toBeDisabled()
      const [cancel] = await Promise.all([
        owner.waitForResponse(res => new URL(res.url()).pathname === '/v1/uploads/' + grant
          && res.request().method() === 'DELETE', { timeout: 10_000 }),
        button(owner, 'Отменить загрузку').click(),
      ])
      expect(cancel.ok()).toBeTruthy()
      await expect(field(owner, 'Сообщение')).toHaveValue(caption)
    } finally { release() }

    // The server received the complete POST but the client lost its response.
    // Retry must check the same upload, not allocate another grant or resend bytes.
    let completed = ''
    let puts = 0
    owner.on('request', request => {
      if (request.method() === 'PUT' && request.headers()['if-none-match'] === '*') puts++
    })
    await owner.route('**/v1/uploads/*/complete', async route => {
      const result = await route.fetch()
      expect(result.ok()).toBeTruthy()
      completed = new URL(route.request().url()).pathname.split('/')[3]
      await route.fulfill({ status: 503, json: { code: 'unavailable' } })
    }, { times: 1 })
    const name = 'Вид.jpg'
    await attach(owner, name, 'image/jpeg', await readFile('../docs/redesign/photo-1.jpg'))
    const retry = button(owner, 'Повторить загрузку')
    await expect(retry).toBeVisible({ timeout: 20_000 })
    await expect(button(owner, 'Отправить')).toBeDisabled()
    await expect(field(owner, 'Подпись')).toHaveValue(caption)
    expect(completed).toMatch(/^[a-f0-9-]{36}$/)
    const [status] = await Promise.all([
      owner.waitForResponse(res => new URL(res.url()).pathname === '/v1/uploads/' + completed
        && res.request().method() === 'GET', { timeout: 10_000 }),
      retry.click(),
    ])
    expect(status.ok()).toBeTruthy()
    await expect(button(owner, 'Отправить')).toBeEnabled({ timeout: 30_000 })
    expect(puts).toBe(1)
    const [posted] = await Promise.all([
      owner.waitForResponse(res => res.request().method() === 'POST'
        && new URL(res.url()).pathname === '/v1' + new URL(url).pathname + '/messages', { timeout: 10_000 }),
      button(owner, 'Отправить').click(),
    ])
    expect(posted.status()).toBe(201)
    const message = await posted.json()
    expect(message).toMatchObject({ kind: 'photo', attachment: { name, has_preview: true } })
    await reader.bringToFront()
    const open = button(reader, 'Открыть ' + name)
    const viewer = reader.getByTestId('media-viewer')
    const photo = viewer.locator('img[src^="blob:"]')
    await expect(open).toBeVisible()
    const position = () => open.evaluate(el => el.getBoundingClientRect().top)
    const y = await position()
    const path = '/v1/messages/' + message.message_id + '/attachment?variant=content'
    await reader.route(url => url.pathname + url.search === path,
      route => route.fulfill({ status: 503, json: { code: 'unavailable' } }), { times: 1 })
    await open.click()
    await button(reader, 'Открыть снова').click()
    await expect.poll(() => photo.evaluate(el => (el as HTMLImageElement).naturalWidth)).toBeGreaterThan(0)
    const width = () => photo.evaluate(el => el.parentElement!.getBoundingClientRect().width)
    const initial = await width()
    expect(initial).toBeGreaterThan(0)
    await button(reader, 'Увеличить').click()
    await expect.poll(width).toBeCloseTo(initial * 2, 0)
    await button(reader, 'Уменьшить').click()
    await expect.poll(width).toBeCloseTo(initial, 0)
    await reader.keyboard.press('Escape')
    await expect(viewer).toHaveCount(0)
    await expect.poll(async () => Math.abs(await position() - y)).toBeLessThan(2)

    await open.click()
    const urlInViewer = await photo.getAttribute('src')
    expect(urlInViewer).toMatch(/^blob:/)
    await button(owner, 'Сведения о чате').click()
    await button(owner, 'Участник @' + username).click()
    await button(owner, 'Исключить из группы').click()
    await button(owner, 'Исключить').click()
    await expect(reader).toHaveURL(/\/chats\/?$/)
    await expect(reader.getByRole('alert')).toHaveText('У вас больше нет доступа к группе')
    await expect(viewer).toHaveCount(0)
    await expect(open).toHaveCount(0)
    await expect.poll(() => reader.evaluate(async uri => {
      try { return (await fetch(uri!)).ok } catch { return false }
    }, urlInViewer)).toBe(false)
    const headers = { 'X-SimpleChat-Client': 'web', 'X-Session-Id': sessionId }
    expect((await reader.request.get(path, { headers })).status()).toBe(404)
  } finally { await reader.close() }
})
