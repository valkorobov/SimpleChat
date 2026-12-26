import { randomBytes } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { button, createGroup, expectOneBubble, field, register } from './chat'
import { invitePair } from './invites'

function posted(page: Page, path: string) {
  return page.waitForResponse(r => r.request().method() === 'POST' && new URL(r.url()).pathname === path)
}

async function prepareReply(page: Page, code: string) {
  const sessionId = await register(page, code, 'queue_' + randomBytes(6).toString('hex'), 'Аня')
  const url = await createGroup(page, 'Кинозал')
  const path = '/v1' + new URL(url).pathname + '/messages'
  const input = field(page, 'Сообщение')
  await input.fill('Идём в кино')
  const [response] = await Promise.all([posted(page, path), button(page, 'Отправить').click()])
  expect(response.status()).toBe(201)
  const { message_id: id } = await response.json()
  await page.getByTestId('message-' + id).getByRole('button', { name: 'Меню сообщения' }).click()
  await button(page, 'Ответить').click()
  await expect(page.getByTestId('reply-preview')).toContainText('Идём в кино')
  return { sessionId, path, input, id }
}

test('После удаления оригинала только явная отправка без цитаты создаёт новый ключ', async ({ page }) => {
  const [code] = invitePair('BE', 'BF')
  const { sessionId, path, input, id } = await prepareReply(page, code)
  const attempts: Record<string, string>[] = []
  await page.route(url => url.pathname === path, async route => {
    const request = route.request()
    if (request.method() !== 'POST') return route.continue()
    attempts.push(request.postDataJSON())
    if (attempts.length === 1) {
      // Delete after the client queued the reply, before the server sees it.
      const deleted = await page.request.delete('/v1/messages/' + id, { headers: {
        Origin: new URL(page.url()).origin, 'X-CSRF-Protection': '1', 'X-SimpleChat-Client': 'web',
        'X-Session-Id': sessionId, 'X-Membership-Id': request.headers()['x-membership-id'],
      } })
      expect(deleted.status()).toBe(200)
    }
    return route.continue()
  })
  const text = 'Буду в семь'
  await input.fill(text)
  const [rejected] = await Promise.all([posted(page, path), button(page, 'Отправить').click()])
  expect(rejected.status()).toBe(409)
  expect(await rejected.json()).toEqual({ code: 'reply_target_deleted' })
  await expect(page.getByText('Не отправлено. Исходное сообщение удалено')).toBeVisible()
  await expect(page.getByTestId('message-history').getByText(text, { exact: true })).toBeVisible()
  await expect(button(page, 'Повторить')).toHaveCount(0)
  await input.fill('Черновик')
  expect(attempts).toEqual([{ kind: 'text', text, client_message_id: expect.any(String), reply_to_message_id: id }])
  const [sent] = await Promise.all([posted(page, path), button(page, 'Отправить без цитаты').click()])
  expect(sent.status()).toBe(201)
  expect(await sent.json()).not.toHaveProperty('reply_to')
  await expectOneBubble(page, 'Вы', text)
  await expect(input).toHaveValue('Черновик')
  expect(attempts).toHaveLength(2)
  expect(attempts[1]).toEqual({ kind: 'text', text, client_message_id: expect.any(String) })
  expect(attempts[1].client_message_id).not.toBe(attempts[0].client_message_id)

  // A server without the replies capability must still allow ordinary message actions.
  await page.route(url => url.pathname === '/v1/chats', async route => {
    const response = await route.fetch()
    const snapshot = await response.json()
    delete snapshot.capabilities
    await route.fulfill({ response, json: snapshot })
  })
  await page.reload()
  await expectOneBubble(page, 'Вы', text)
  await button(page, 'Меню сообщения').click()
  await expect(button(page, 'Изменить')).toBeVisible()
  await expect(button(page, 'Ответить')).toHaveCount(0)
})

test('Потеря подтверждения ответа стикером сохраняет черновик и одну связанную запись', async ({ page }) => {
  const [code] = invitePair('BG', 'BH')
  const { path, input, id } = await prepareReply(page, code)
  let committedStatus: number | undefined
  const attempts: Record<string, string>[] = []
  await page.route(url => url.pathname === path, async route => {
    if (route.request().method() !== 'POST') return route.continue()
    attempts.push(route.request().postDataJSON())
    if (attempts.length > 1) return route.continue()
    const response = await route.fetch({ maxRedirects: 0 })
    committedStatus = response.status()
    await route.abort('connectionreset')
  })
  await input.fill('Допишу позже')
  await button(page, 'Стикеры').click()
  const sticker = 'Стикер Спокойной ночи'
  await Promise.all([
    page.waitForEvent('requestfailed', r => r.method() === 'POST' && new URL(r.url()).pathname === path),
    button(page, sticker).click(),
  ])
  expect(committedStatus).toBe(201)
  await expectOneBubble(page, 'Вы', sticker)
  await expect(input).toHaveValue('Допишу позже')
  await expect(page.getByTestId('reply-preview')).toHaveCount(0)
  const quote = button(page, 'Перейти к сообщению, Вы, Идём в кино')
  await expect(quote).toBeVisible()
  const [history] = await Promise.all([
    page.waitForResponse(r => r.request().method() === 'GET' && new URL(r.url()).pathname === path),
    page.reload(),
  ])
  expect(attempts).toEqual([{ kind: 'sticker', sticker_id: expect.any(String),
    client_message_id: expect.any(String), reply_to_message_id: id }])
  expect((await history.json()).items).toMatchObject([
    { message_id: id },
    { kind: 'sticker', sticker_id: attempts[0].sticker_id, client_message_id: attempts[0].client_message_id,
      reply_to: { message_id: id } },
  ])
  await expectOneBubble(page, 'Вы', sticker)
  await expect(quote).toBeVisible()
})
