import { randomBytes } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { button, field, find, register } from './chat'
import { invitePair } from './invites'

async function save(page: Page, color: string) {
  const png = await page.evaluate(fill => {
    const canvas = document.createElement('canvas')
    canvas.width = canvas.height = 64
    const context = canvas.getContext('2d')!
    context.fillStyle = fill
    context.fillRect(0, 0, canvas.width, canvas.height)
    return canvas.toDataURL().split(',')[1]
  }, color)
  const [chooser] = await Promise.all([page.waitForEvent('filechooser'), button(page, 'Изменить аватар').click()])
  await chooser.setFiles({ name: 'avatar.png', mimeType: 'image/png', buffer: Buffer.from(png, 'base64') })
  await button(page, 'Сохранить аватар').click({ timeout: 30_000 })
  await expect(button(page, 'Изменить аватар')).toBeVisible()
}

test('Аватар обновляется во второй сессии и у собеседника без сообщений', async ({
  browser, baseURL, page,
}) => {
  test.setTimeout(90_000)
  const [mine, theirs] = invitePair('W', 'X')
  const suffix = randomBytes(6).toString('hex')
  const username = 'photo_' + suffix
  const password = randomBytes(24).toString('base64url')
  const options = { baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' as const }
  const other = await browser.newContext(options)
  const peer = await browser.newContext(options)
  try {
    const device = await other.newPage()
    const reader = await peer.newPage()
    await register(page, mine, username, 'Мария', password)
    await register(reader, theirs, 'contact_' + suffix, 'Антон')
    await device.goto('/')
    await field(device, 'Логин').fill('login_' + username)
    try { await field(device, 'Пароль').fill(password) }
    catch { throw new Error('Не удалось заполнить пароль') }
    await button(device, 'Войти').click()
    await expect(button(device, 'Новый чат')).toBeVisible()
    await button(reader, 'Новый чат').click()
    await find(reader, username)
    await button(reader, 'Открыть чат').click()
    await expect(reader).toHaveURL(/\/chats\/[0-9a-f-]{36}$/)
    await button(page, 'Настройки').click()
    const image = (view: Page) => view.locator('img[src^="blob:"]').first()
    for (const color of ['#009966', '#ff8844']) {
      const previous = await Promise.all([device, reader].map(async view =>
        await image(view).count() ? image(view).getAttribute('src') : null))
      await save(page, color)
      for (const [index, view] of [device, reader].entries()) {
        await expect.poll(async () => image(view).evaluate((img: HTMLImageElement, before) =>
          img.src !== before && img.complete && img.naturalWidth === 512, previous[index])).toBe(true)
      }
    }
  } finally {
    await Promise.all([other.close(), peer.close()])
  }
})
