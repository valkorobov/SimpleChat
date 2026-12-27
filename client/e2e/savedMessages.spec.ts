import { randomBytes } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { button, createGroup, field, register } from './chat'
import { invitePair } from './invites'

const composer = (page: Page) => field(page, 'Сообщение')
const menu = (page: Page, id: string) => page.getByTestId('message-' + id).getByRole('button', { name: 'Меню сообщения' })
const posted = (page: Page) => page.waitForResponse(r => r.url().endsWith('/messages') && r.request().method() === 'POST')
const success = (page: Page) => page.getByText('Сохранено в Избранном', { exact: true })

test('Избранное создаётся только при сохранении, сохраняет черновик и открывает копию', async ({ page }) => {
  test.skip(process.env.SIMPLECHAT_E2E_SAVED !== '1')
  test.setTimeout(90_000)
  const [code] = invitePair('SA', 'SB')
  await register(page, code, 'saved_' + randomBytes(5).toString('hex'), 'Лена')
  let created = 0
  page.on('request', request => { if (request.url().endsWith('/chats/saved')) created++ })
  const source = await createGroup(page, 'Поход')
  await composer(page).fill('Список вещей')
  const sent = posted(page)
  await composer(page).press('Enter')
  const original = await (await sent).json()
  await composer(page).fill('Мой черновик')
  await menu(page, original.message_id).click()
  await button(page, 'Переслать').click()
  await button(page, 'Избранное').click()
  await expect(page.getByText('Кому · Избранное')).toBeVisible()
  await button(page, 'Закрыть').click()
  expect(created).toBe(0)
  await menu(page, original.message_id).click()
  // The initial command may fail before a destination exists.
  await page.route('**/v1/chats/saved', route => route.fulfill({ status: 503, json: { code: 'unavailable' } }), { times: 1 })
  const forwarded = posted(page)
  await button(page, 'В Избранное').click()
  await expect(page.getByText('Не удалось сохранить сообщение', { exact: true })).toBeVisible()
  await button(page, 'Повторить').click()
  const copy = await (await forwarded).json()
  await expect(success(page)).toBeVisible()
  expect(created).toBe(2)
  await expect(page).toHaveURL(source)
  await expect(composer(page)).toHaveValue('Мой черновик')
  await button(page, 'Открыть').click()
  await expect(page).not.toHaveURL(source)
  const saved = page.url()
  await expect(page.getByRole('link', { name: 'Открыть исходное сообщение в группе «Поход»' })).toBeVisible()
  await menu(page, copy.message_id).click()
  await expect(button(page, 'В Избранное')).toHaveCount(0)
  await button(page, 'Удалить из Избранного').click()
  await expect(page.getByText('Удалить сообщение из Избранного?')).toBeVisible()
  await button(page, 'Удалить из Избранного').click()
  await expect(page.getByText(/Отправляйте сюда заметки/)).toBeVisible()
  await composer(page).fill('Личная заметка')
  const note = posted(page)
  await composer(page).press('Enter')
  const noteId = (await (await note).json()).message_id
  await page.reload()
  await expect(page.getByTestId('message-' + noteId)).toContainText('Личная заметка')
  const savedRow = page.getByTestId('chat-row-' + saved.split('/').pop())
  await savedRow.click({ button: 'right' })
  await expect(button(page, 'Отключить уведомления')).toHaveCount(0)
  await button(page, 'В архив').click()
  await expect(savedRow).toHaveCount(0)
  await page.getByRole('button', { name: /^Поход,/ }).click()
  await menu(page, original.message_id).click()
  await button(page, 'Переслать').click()
  await button(page, 'Избранное').click()
  // Drop the acknowledgement after commit. Reconciliation must find exactly one copy.
  let dropped = false
  await page.route('**/v1/chats/*/messages', async route => {
    if (dropped || route.request().method() !== 'POST') return route.continue()
    const result = await route.fetch()
    expect(result.status()).toBe(201)
    dropped = true
    await route.abort()
  })
  await button(page, 'Сохранить').click()
  await expect(success(page)).toBeVisible()
  expect(dropped).toBe(true)
  await expect(savedRow).toHaveCount(0)
  await button(page, 'Настройки').click()
  await button(page, 'Избранное').click()
  await expect(page).toHaveURL(saved)
  await expect(page.getByTestId(/^message-/).getByText('Список вещей', { exact: true })).toHaveCount(1)
  await expect(page.getByRole('link', { name: 'Открыть исходное сообщение в группе «Поход»' })).toBeVisible()
  expect(created).toBe(2)
})

test('Два сохранения во время первого открытия используют одно Избранное', async ({ page }) => {
  test.skip(process.env.SIMPLECHAT_E2E_SAVED !== '1')
  const [code] = invitePair('SC', 'SD')
  await register(page, code, 'saved_' + randomBytes(5).toString('hex'), 'Лена')
  await createGroup(page, 'Сборы')
  const ids = []
  for (const text of ['Взять палатку', 'Взять карту']) {
    await composer(page).fill(text)
    const result = posted(page)
    await composer(page).press('Enter')
    ids.push((await (await result).json()).message_id)
  }
  let release!: () => void
  const gate = new Promise<void>(resolve => { release = resolve })
  let opens = 0
  await page.route('**/v1/chats/saved', async route => {
    opens++
    await gate
    await route.continue()
  })
  const commands = new Set<string>()
  page.on('response', response => {
    if (response.url().endsWith('/messages') && response.status() === 201) {
      commands.add(response.request().postDataJSON().client_message_id)
    }
  })
  try {
    for (const id of [ids[0], ids[0], ids[1]]) {
      await menu(page, id).click()
      await button(page, 'В Избранное').click()
    }
  } finally { release() }
  await expect.poll(() => commands.size).toBe(2)
  await button(page, 'Новый чат').click()
  await button(page, 'Избранное').click()
  for (const text of ['Взять палатку', 'Взять карту']) {
    await expect(page.getByTestId(/^message-/).getByText(text, { exact: true })).toHaveCount(1)
  }
  expect(opens).toBe(1)
})

test('Личные заметки работают до создания других чатов', async ({ page }) => {
  test.skip(process.env.SIMPLECHAT_E2E_SAVED !== '1')
  await page.setViewportSize({ width: 390, height: 844 })
  const [code] = invitePair('SE', 'SF')
  await register(page, code, 'saved_' + randomBytes(5).toString('hex'), 'Лена')
  await button(page, 'Настройки').click()
  const opening = page.waitForResponse(r => r.url().endsWith('/chats/saved'))
  await button(page, 'Избранное').click()
  expect((await opening).status()).toBe(201)
  await expect(page.getByText(/Отправляйте сюда заметки/)).toBeVisible()
  await composer(page).fill('План поездки')
  const sent = posted(page)
  await composer(page).press('Enter')
  const note = await (await sent).json()
  await menu(page, note.message_id).click()
  await button(page, 'Изменить').click()
  await field(page, 'Текст сообщения').fill('План велопохода')
  await button(page, 'Сохранить').click()
  await expect(page.getByTestId('message-' + note.message_id)).toContainText('План велопохода')
  await menu(page, note.message_id).click()
  await button(page, 'Ответить').click()
  await composer(page).fill('Проверить маршрут')
  const reply = posted(page)
  await composer(page).press('Enter')
  expect((await (await reply).json()).reply_to.message_id).toBe(note.message_id)
  await menu(page, note.message_id).click()
  await button(page, 'Переслать').click()
  await expect(page.getByText('Для пересылки нужен другой доступный чат.')).toBeVisible()
})
