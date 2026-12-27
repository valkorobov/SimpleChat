import { randomBytes } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { expect, test, type Page } from '@playwright/test'
import { button, createGroup, field, register } from './chat'
import { invitePair } from './invites'

// The first navigation of a new tab must be intercepted on the browser context.
async function interceptLinks(page: Page) {
  const requests: string[] = []
  await page.context().route(url => url.hostname === 'links.example.test', async route => {
    requests.push(route.request().url())
    await route.fulfill({ contentType: 'text/html; charset=utf-8', body: '<title>Маршрут</title><link rel="icon" href="data:,">' })
  })
  return requests
}

test('Ссылки рядом с упоминанием, меню браузера, переход с клавиатуры и правка', async ({ page }) => {
  const requests = await interceptLinks(page)
  const [code] = invitePair('AU', 'AV')
  const username = 'links_' + randomBytes(6).toString('hex')
  await register(page, code, username, 'Аня')
  const url = await createGroup(page, 'Прогулка')
  const input = field(page, 'Сообщение')
  const first = 'https://links.example.test/a_(b)'
  const second = 'http://links.example.test/map?x=1&y=2'
  const invalid = 'https:// https://user:pass@links.example.test/ javascript:void(0) ' +
    '<a href="https://links.example.test/html">HTML</a>'
  const original = '📍 @' + username + ', смотри (' + first + ').\n«' + second + '»\n' + invalid
  await input.fill('📍 @lin')
  await button(page, 'Упомянуть @' + username).click()
  await input.fill(original)
  const [posted] = await Promise.all([
    page.waitForResponse(res => res.request().method() === 'POST'
      && new URL(res.url()).pathname === '/v1' + new URL(url).pathname + '/messages'),
    button(page, 'Отправить').click(),
  ])
  expect(posted.status()).toBe(201)
  const message = await posted.json()
  expect(message.mentions).toEqual([{ account_id: expect.any(String), start: 2, end: 3 + username.length }])
  const row = page.getByTestId('message-' + message.message_id)
  const links = row.getByRole('link')
  await expect(links).toHaveText([first, second])
  await page.reload()
  await expect(links).toHaveText([first, second])
  await expect(row).toContainText(original)
  await expect(row.getByText('@' + username, { exact: true })).toHaveCSS('font-weight', '600')
  const sidebar = page.getByTestId('chat-sidebar')
  await expect(sidebar).toContainText(first)
  await expect(sidebar.getByRole('link')).toHaveCount(0)
  const link = links.first()
  await expect(link).toHaveAttribute('href', first)
  await expect(link).toHaveAttribute('target', '_blank')
  expect((await link.getAttribute('rel'))?.split(/\s+/)).toEqual(expect.arrayContaining(['noopener', 'noreferrer']))
  await expect(link).toHaveCSS('text-decoration-line', 'underline')
  await link.click({ button: 'right' })
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(await link.evaluate(node => {
    const options = { bubbles: true, cancelable: true }
    return node.dispatchEvent(new MouseEvent('contextmenu', options)) &&
      node.dispatchEvent(new KeyboardEvent('keydown', { ...options, key: 'F10', shiftKey: true }))
  })).toBe(true)
  await row.getByLabel(/^Вы, 📍/).focus()
  await page.keyboard.press('Tab')
  await expect(row.getByRole('button', { name: '@' + username, exact: true })).toBeFocused()
  await page.keyboard.press('Tab')
  await expect(link).toBeFocused()
  await expect(link).not.toHaveCSS('outline-style', 'none')
  expect(requests).toEqual([])
  const [tab] = await Promise.all([
    page.context().waitForEvent('page', { timeout: 10_000 }),
    page.keyboard.press('Enter'),
  ])
  await expect(tab).toHaveTitle('Маршрут')
  await expect(tab).toHaveURL(first)
  expect(await tab.evaluate(() => !window.opener && !document.referrer)).toBe(true)
  await tab.close()
  await page.bringToFront()
  await expect(page).toHaveURL(url)

  // Keep the user's system clipboard intact while exercising the message command.
  await page.evaluate(() => {
    let text = ''
    Object.defineProperty(navigator, 'clipboard', { value: {
      writeText: async (value: string) => { text = value }, readText: async () => text,
    } })
  })
  const menu = button(page, 'Меню сообщения')
  await menu.click()
  await button(page, 'Скопировать').click()
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(original)
  await menu.click()
  await button(page, 'Изменить').click()
  const long = 'https://links.example.test/' + 'a'.repeat(240)
  await field(page, 'Текст сообщения').fill(long)
  await button(page, 'Сохранить').click()
  await expect(links).toHaveText([long])
  await expect(link).toHaveAttribute('href', long)
  for (const width of [320, 839, 840, 1440]) {
    await page.setViewportSize({ width, height: 640 })
    await expect.poll(() => link.evaluate(node => {
      // The touch target is a single box. Measure the text lines inside it.
      const range = document.createRange()
      range.selectNodeContents(node)
      const lines = [...range.getClientRects()]
      return lines.length > 1 && lines.every(rect => rect.left >= 0 && rect.right <= innerWidth + 1)
    })).toBe(true)
  }
  expect(requests).toEqual([first])
})

test('Ссылка в подписи к фото доступна в чате и при просмотре без фоновой загрузки', async ({ page }) => {
  test.setTimeout(90_000)
  const requests = await interceptLinks(page)
  const [code] = invitePair('AW', 'AX')
  await register(page, code, 'caption_' + randomBytes(6).toString('hex'), 'Ян')
  await createGroup(page, 'Фотографии')
  const [picker] = await Promise.all([page.waitForEvent('filechooser'), button(page, 'Прикрепить файл').click()])
  await picker.setFiles({
    name: 'Мост.jpg', mimeType: 'image/jpeg', buffer: await readFile('../docs/redesign/photo-1.jpg'),
  })
  const url = 'https://links.example.test/photo'
  await field(page, 'Подпись').fill('Вот он, ' + url + '!')
  await expect(button(page, 'Отправить')).toBeEnabled({ timeout: 30_000 })
  await button(page, 'Отправить').click()
  const link = page.getByTestId('message-history').getByRole('link', { name: url })
  await expect(link).toHaveAttribute('href', url)
  await button(page, 'Открыть Мост.jpg').click()
  const viewer = page.getByTestId('media-viewer')
  const caption = viewer.locator('..').getByRole('link', { name: url })
  await expect(caption).toBeVisible()
  await expect(caption).toHaveAttribute('href', url)
  expect(requests).toEqual([])
  const [tab] = await Promise.all([page.context().waitForEvent('page', { timeout: 10_000 }), caption.click()])
  await expect(tab).toHaveURL(url)
  await tab.close()
  await page.bringToFront()
  await button(page, 'Закрыть').click()
  await expect(viewer).toHaveCount(0)
  await expect(link).toBeVisible()
  expect(requests).toEqual([url])
})
