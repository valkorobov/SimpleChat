import { randomBytes } from 'node:crypto'
import { expect, test, type Locator, type Page } from '@playwright/test'
import { button, createGroup, field, invite, join, register } from './chat'
import { invitePair } from './invites'

const input = (page: Page) => field(page, 'Сообщение')
const preview = (page: Page) => page.getByTestId('reply-preview')
const row = (page: Page, id: string) => page.getByTestId('message-' + id)
const quote = (page: Page, id: string) => page.getByTestId('reply-quote-' + id)
const back = (page: Page) => button(page, 'Вернуться к ответу')

async function post(page: Page, text: string) {
  await input(page).fill(text)
  const [response] = await Promise.all([
    page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/messages')),
    input(page).press('Enter'),
  ])
  expect(response.status()).toBe(201)
  const sent = await response.json()
  await expect(row(page, sent.message_id)).toBeAttached()
  return sent
}

async function reply(page: Page, id: string) {
  const menu = row(page, id).getByRole('button', { name: 'Меню сообщения' })
  await menu.click()
  await button(page, 'Ответить').click()
  await expect(preview(page)).toBeVisible()
  await expect(input(page)).toBeFocused()
}

const top = (locator: Locator) => locator.evaluate(node => node.getBoundingClientRect().top)

test('Ответ в группе сохраняет упоминание, обновляется после правки и очищает удалённый оригинал',
  async ({ page, browser, baseURL }) => {
    const [first, second] = invitePair('AY', 'AZ')
    const suffix = randomBytes(6).toString('hex')
    const author = 'author_' + suffix
    const reader = await browser.newPage({ baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block',
      viewport: { width: 390, height: 740 } })
    try {
      await Promise.all([register(page, first, author, 'Анна'), register(reader, second, 'reader_' + suffix, 'Иван')])
      const url = await createGroup(page, 'Планы')
      await invite(page, 'reader_' + suffix)
      await join(reader, url, 'Планы')
      await button(page, 'Закрыть').click()
      const original = await post(page, '📍 Встречаемся в https://example.test/park')
      const id = original.message_id
      await reader.bringToFront()
      await input(reader).fill('Привет @aut')
      await button(reader, 'Упомянуть @' + author).click()
      const draft = await input(reader).inputValue()
      await reply(reader, id)
      await expect(preview(reader)).toContainText('Анна')
      await expect(preview(reader)).toContainText(original.text)
      await input(reader).dispatchEvent('compositionstart')
      await input(reader).dispatchEvent('keydown', { key: 'Escape' })
      await input(reader).dispatchEvent('keydown', { key: 'Enter' })
      await input(reader).dispatchEvent('compositionend')
      await expect(preview(reader)).toBeVisible()
      await input(reader).press('Escape')
      await expect(preview(reader)).toHaveCount(0)
      await expect(input(reader)).toHaveValue(draft)
      const bubble = row(reader, id).getByLabel(/^Анна, 📍/)
      await bubble.focus()
      await reader.keyboard.press('Shift+F10')
      await button(reader, 'Ответить').click()
      await expect(input(reader)).toBeFocused()
      await button(reader, 'К чатам').click()
      await reader.getByRole('button', { name: /^Планы,/ }).click()
      await expect(preview(reader)).toContainText(original.text)
      await expect(input(reader)).toHaveValue(draft)
      const sent = await post(reader, draft + 'буду в семь')
      expect(sent.reply_to.message_id).toBe(id)
      expect(sent.mentions).toHaveLength(1)
      const card = quote(reader, sent.message_id)
      await expect(card).toHaveAccessibleName('Перейти к сообщению, Анна, ' + original.text)
      await expect(card.getByRole('link')).toHaveCount(0)
      await expect(preview(reader)).toHaveCount(0)
      await expect(quote(page, sent.message_id)).toContainText(original.text)

      await input(reader).fill('Ещё один ответ')
      await reply(reader, id)
      await page.bringToFront()
      const menu = row(page, id).getByRole('button', { name: 'Меню сообщения' })
      await menu.click()
      await button(page, 'Изменить').click()
      await field(page, 'Текст сообщения').fill('Встречаемся у метро')
      await button(page, 'Сохранить').click()
      await expect(card).toContainText('Встречаемся у метро')
      await expect(preview(reader)).toContainText('Встречаемся у метро')
      await menu.click()
      await button(page, 'Удалить для всех').click()
      await button(page, 'Удалить').click()
      await reader.bringToFront()
      await expect(card).toHaveText('Сообщение удалено')
      await expect(card).not.toHaveAttribute('role', 'button')
      await expect(button(reader, 'Отправить')).toBeDisabled()
      await button(reader, 'Убрать цитату').click()
      await expect(input(reader)).toHaveValue('Ещё один ответ')
      await expect(button(reader, 'Отправить')).toBeEnabled()
      await expect(reader.getByText('Встречаемся у метро', { exact: false })).toHaveCount(0)
    } finally { await reader.close() }
  })

test('Переход к загруженному оригиналу и отдельный контекст после перезагрузки', async ({ page }) => {
  test.setTimeout(120_000)
  const [code] = invitePair('BA', 'BB')
  await page.setViewportSize({ width: 390, height: 700 })
  const sessionId = await register(page, code, 'timeline_' + randomBytes(6).toString('hex'), 'Маша')
  const url = await createGroup(page, 'Архив')
  for (let i = 0; i < 21; i++) await post(page, 'До встречи №' + i)
  const { message_id: id } = await post(page, 'Где встретимся в субботу?')
  await reply(page, id)
  // Populate history through another tab so that the draft remains selected here.
  const other = await page.context().newPage()
  await other.goto(url)
  for (let i = 0; i < 55; i++) await post(other, 'Вариант маршрута №' + i)
  await other.close()
  await page.bringToFront()
  await expect(page.getByTestId('message-history').getByText('Вариант маршрута №54')).toBeAttached()
  const sent = await post(page, 'У реки')
  const card = quote(page, sent.message_id)
  const path = '/v1' + new URL(url).pathname + '/messages/' + id + '/context'
  const context = page.getByTestId('reply-context')
  let requests = 0
  page.on('request', r => { if (new URL(r.url()).pathname === path) requests++ })

  await expect(card).toBeInViewport()
  const position = await top(card)
  await card.focus()
  await page.keyboard.press('Enter')
  await expect(row(page, id)).toBeInViewport()
  await expect(back(page)).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(card).toBeFocused()
  await expect.poll(async () => Math.abs(await top(card) - position)).toBeLessThanOrEqual(2)
  expect(requests).toBe(0)

  await page.reload()
  await expect(card).toBeInViewport()
  await expect(row(page, id)).toHaveCount(0)
  const y = await top(card)
  await page.route(url => url.pathname === path, route => route.abort(), { times: 1 })
  await card.click()
  await expect(button(page, 'Попробовать снова')).toBeVisible()
  expect(Math.abs(await top(card) - y)).toBeLessThanOrEqual(2)
  await button(page, 'Попробовать снова').click()
  await expect(context.getByTestId('message-' + id)).toBeInViewport()
  await expect(context.getByText('Вариант маршрута №0')).toBeInViewport()
  await back(page).click()
  await expect(context).toHaveCount(0)
  await expect(card).toBeFocused()
  await expect.poll(async () => Math.abs(await top(card) - y)).toBeLessThanOrEqual(2)
  await expect(row(page, id)).toHaveCount(0)
  await expect(button(page, 'Загрузить предыдущие сообщения')).toBeAttached()
  expect(requests).toBe(2)

  await card.click()
  await context.getByTestId('message-' + id).getByRole('button', { name: 'Меню сообщения' }).click()
  await button(page, 'Ответить').click()
  await expect(input(page)).toBeFocused()
  await expect(preview(page)).toContainText('Где встретимся в субботу?')
  const another = await post(page, 'К десяти часам')
  expect(another.reply_to.message_id).toBe(id)
  await expect(context).toHaveCount(0)
  await expect(quote(page, another.message_id)).toBeInViewport()
  await expect(row(page, id)).toHaveCount(0)

  // Hold a real response with the old text until the deletion event has been applied.
  await page.route(url => url.pathname === path, async route => {
    const response = await route.fetch()
    const before = await response.json()
    expect(before.items.find((item: { message_id: string }) => item.message_id === id).text)
      .toBe('Где встретимся в субботу?')
    const deleted = await page.request.delete('/v1/messages/' + id, { headers: {
      Origin: new URL(page.url()).origin, 'X-CSRF-Protection': '1', 'X-SimpleChat-Client': 'web',
      'X-Session-Id': sessionId, 'X-Membership-Id': before.membership_id,
    } })
    expect(deleted.status()).toBe(200)
    await expect(card).toHaveText('Сообщение удалено')
    await route.fulfill({ response })
  }, { times: 1 })
  await card.click()
  await expect(context.getByTestId('message-' + id)).toContainText('Сообщение удалено')
  await expect(page.getByText('Где встретимся в субботу?', { exact: false })).toHaveCount(0)
  await back(page).click()
  await expect(quote(page, another.message_id)).toHaveText('Сообщение удалено')
})

test('Ответ документом сохраняет выбранный файл при смене цели', async ({ page }) => {
  const [code] = invitePair('BC', 'BD')
  await register(page, code, 'files_' + randomBytes(6).toString('hex'), 'Олег')
  await createGroup(page, 'Смета')
  const first = await post(page, 'Скинь смету')
  const second = await post(page, 'Нужна новая версия')
  await reply(page, first.message_id)
  const [picker] = await Promise.all([page.waitForEvent('filechooser'), button(page, 'Прикрепить файл').click()])
  await picker.setFiles({ name: 'Расчёт.txt', mimeType: 'text/plain', buffer: Buffer.from('100') })
  const caption = field(page, 'Подпись')
  await caption.fill('Проверь')
  await expect(button(page, 'Отправить')).toBeEnabled({ timeout: 30_000 })
  await row(page, second.message_id).getByRole('button', { name: 'Меню сообщения' }).click()
  await button(page, 'Ответить').click()
  await expect(caption).toHaveValue('Проверь')
  await expect(preview(page)).toContainText(second.text)
  const [response] = await Promise.all([
    page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/messages')),
    button(page, 'Отправить').click(),
  ])
  expect(await response.json()).toMatchObject({
    kind: 'file', text: 'Проверь', attachment: { name: 'Расчёт.txt' }, reply_to: { message_id: second.message_id },
  })
  await expect(preview(page)).toHaveCount(0)
})
