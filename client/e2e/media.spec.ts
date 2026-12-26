import { randomBytes } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { expect, test, type Page } from '@playwright/test'
import { button, expectOneBubble, field, find, register } from './chat'
import { invitePair } from './invites'

async function remove(page: Page) {
  await button(page, 'Меню сообщения').click()
  await button(page, 'Удалить для всех').click()
  await button(page, 'Удалить').click()
}

test('Загрузка документа, правка подписи, скачивание, отзыв доступа и стикер', async ({
  browser, baseURL,
}) => {
  test.setTimeout(90_000)
  const [codeK, codeL] = invitePair('K', 'L')
  const suffix = randomBytes(6).toString('hex')
  const options = { baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' as const }
  const desktop = await browser.newContext({ ...options, viewport: { width: 1440, height: 900 } })
  const mobile = await browser.newContext({ ...options, viewport: { width: 390, height: 844 } })
  try {
    const [sender, reader] = await Promise.all([desktop.newPage(), mobile.newPage()])
    const [, sessionId] = await Promise.all([
      register(sender, codeK, 'sender_' + suffix, 'Ева'),
      register(reader, codeL, 'reader_' + suffix, 'Ян'),
    ])
    await button(sender, 'Новый чат').click()
    await find(sender, 'reader_' + suffix)
    await button(sender, 'Открыть чат').click()
    await expect(sender).toHaveURL(/\/chats\/[0-9a-f-]{36}$/)
    const messages = '/v1' + new URL(sender.url()).pathname + '/messages'
    const name = 'заметки.md'
    const body = Buffer.from('Купить кофе и молоко\n' + suffix + '\n')
    const [chooser] = await Promise.all([
      sender.waitForEvent('filechooser', { timeout: 10_000 }),
      button(sender, 'Прикрепить файл').click(),
    ])
    const [put] = await Promise.all([
      sender.waitForResponse(res => res.request().method() === 'PUT'
        && res.request().headers()['if-none-match'] === '*', { timeout: 15_000 }),
      chooser.setFiles({ name, mimeType: 'text/markdown', buffer: body }),
    ])
    expect(put.ok()).toBe(true)
    const caption = 'Список покупок'
    await field(sender, 'Подпись').fill(caption)
    await expect(button(sender, 'Отправить')).toBeEnabled({ timeout: 30_000 })
    const [posted] = await Promise.all([
      sender.waitForResponse(res => res.request().method() === 'POST'
        && new URL(res.url()).pathname === messages, { timeout: 10_000 }),
      button(sender, 'Отправить').click(),
    ])
    expect(posted.status()).toBe(201)
    const message = await posted.json()
    expect(message.kind).toBe('file')
    expect(message.attachment).toMatchObject({ name, mime: 'application/octet-stream', has_preview: false })
    const file = sender.getByTestId('message-' + message.message_id)
    await expect(file.getByTitle('Отправлено')).toBeVisible()
    await reader.bringToFront()
    await reader.getByRole('button', { name: /^Ева/ }).click()
    await expectOneBubble(reader, 'Ева', caption)
    await expect(file.getByTitle('Прочитано')).toBeVisible()
    const corrected = 'Купить до субботы'
    await button(sender, 'Меню сообщения').click()
    await button(sender, 'Изменить').click()
    await field(sender, 'Подпись').fill(corrected)
    await button(sender, 'Сохранить').click()
    await expectOneBubble(reader, 'Ева', corrected)
    await expect(file.getByTitle('Прочитано')).toBeVisible()
    const [download] = await Promise.all([
      reader.waitForEvent('download', { timeout: 10_000 }),
      button(reader, 'Скачать ' + name).click(),
    ])
    expect(download.suggestedFilename()).toBe(name)
    expect(await readFile(await download.path())).toEqual(body)
    await remove(sender)
    await expect(reader.getByLabel(/^Ева, Сообщение удалено, /)).toBeVisible()
    await expect(file.getByTitle(/Отправлено|Прочитано/)).toHaveCount(0)
    await expect(button(reader, 'Скачать ' + name)).toHaveCount(0)
    await expect(reader.getByText(corrected)).toHaveCount(0)
    const path = '/v1/messages/' + message.message_id + '/attachment?variant=content'
    const headers = { 'X-SimpleChat-Client': 'web', 'X-Session-Id': sessionId }
    expect((await reader.request.get(path, { headers })).status()).toBe(404)

    // Send from the other browser. A sticker must leave the unsent text intact.
    const draft = 'Ещё допишу'
    await field(reader, 'Сообщение').fill(draft)
    await button(reader, 'Стикеры').click()
    const sticker = 'Стикер Солнечного дня'
    await button(reader, sticker).click()
    await expectOneBubble(sender, 'Ян', sticker)
    await expect(field(reader, 'Сообщение')).toHaveValue(draft)
    await sender.bringToFront()
    await expect(reader.getByTestId('message-history').getByLabel(/^Вы, Стикер Солнечного дня,/))
      .toHaveAttribute('aria-label', /, Прочитано$/)
    await button(sender, 'Меню сообщения').click()
    await button(sender, 'Поставить реакцию 👍').click()
    await expect(reader.getByLabel('👍 1', { exact: true })).toBeVisible()
    await remove(reader)
    await expect(reader.getByLabel(/^(Вы|Ева), Сообщение удалено, /)).toHaveCount(2)
    await expect(sender.getByLabel('👍 1', { exact: true })).toHaveCount(0)
    await expect(sender.getByLabel(/^Ян, Стикер/)).toHaveCount(0)
  } finally {
    await Promise.all([desktop.close(), mobile.close()])
  }
})
