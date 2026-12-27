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

test('Аватар обновляется у всех, закрепление только в сессиях своего аккаунта', async ({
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

    await button(page, 'Профиль').click()
    await button(page, 'Удалить аватар').click()
    await expect(page.getByText('Удалить аватар из профиля?')).toBeVisible()
    await button(page, 'Удалить аватар').click()
    await expect(page.getByText('Аватар удалён.')).toBeVisible()
    await expect(button(page, 'Удалить аватар')).toHaveCount(0)
    for (const view of [page, device, reader]) await expect(image(view)).toHaveCount(0)
    await button(page, 'К настройкам').click()

    // The recipient only sees a new direct chat after the first message.
    // Keep the avatar assertions above independent of message delivery.
    await button(page, 'Закрыть').click()
    await field(reader, 'Сообщение').fill('Привет')
    await button(reader, 'Отправить').click()
    const chat = 'chat-row-' + new URL(reader.url()).pathname.split('/').pop()
    const first = page.getByTestId(chat)
    const second = device.getByTestId(chat)
    const contact = reader.getByTestId(chat)
    await expect(first).toHaveAccessibleName(/Непрочитанных: 1/)
    await expect(second).toHaveAccessibleName(/Непрочитанных: 1/)
    await expect(contact).toBeVisible()
    await first.press('Shift+F10')
    await button(page, 'Закрепить').click()
    await expect(first).toHaveAccessibleName(/Закреплено, Непрочитанных: 1/)
    await expect(second).toHaveAccessibleName(/Закреплено, Непрочитанных: 1/)
    await expect(contact).not.toHaveAccessibleName(/Закреплено/)
    await second.press('Shift+F10')
    await button(device, 'Открепить').click()
    await expect(second).not.toHaveAccessibleName(/Закреплено/)
    await expect(first).not.toHaveAccessibleName(/Закреплено/)
    await expect(first).toHaveAccessibleName(/Непрочитанных: 1/)
    await expect(second).toHaveAccessibleName(/Непрочитанных: 1/)
  } finally {
    await Promise.all([other.close(), peer.close()])
  }
})
