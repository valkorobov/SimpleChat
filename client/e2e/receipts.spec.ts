import { randomBytes } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { button, field, find, register } from './chat'
import { invitePair } from './invites'

test('Прочтение обновляет сообщение и список на двух устройствах автора, включая возврат в сеть', async ({
  browser, baseURL, page: sender,
}) => {
  const [a, b] = invitePair('AQ', 'AR')
  const suffix = randomBytes(6).toString('hex')
  const username = 'author_' + suffix
  const contact = 'reader_' + suffix
  const password = randomBytes(24).toString('base64url')
  const options = { baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' as const }
  const other = await browser.newContext({ ...options, viewport: { width: 320, height: 640 } })
  const reader = await browser.newPage({ ...options, viewport: { width: 390, height: 844 } })
  try {
    const list = await other.newPage()
    await register(sender, a, username, 'Марина', password)
    await register(reader, b, contact, 'Андрей')
    await list.goto('/')
    await field(list, 'Логин').fill('login_' + username)
    try { await field(list, 'Пароль').fill(password) }
    catch { throw new Error('Не удалось заполнить пароль') }
    await button(list, 'Войти').click()
    await expect(button(list, 'Новый чат')).toBeVisible()

    await button(sender, 'Новый чат').click()
    await find(sender, contact)
    await button(sender, 'Открыть чат').click()
    await expect(sender).toHaveURL(/\/chats\/[0-9a-f-]{36}$/)
    const id = 'chat-row-' + sender.url().split('/').pop()
    const row = (page: Page) => page.getByTestId(id)
    const feed = sender.getByTestId('message-history')
    const draft = field(sender, 'Сообщение')
    const send = async (text: string) => {
      await draft.fill(text)
      await button(sender, 'Отправить').click()
      for (const page of [sender, list]) {
        await expect(row(page)).toContainText(text)
        await expect(row(page)).toHaveAccessibleName(/, Отправлено$/)
        await expect(row(page).getByTitle('Отправлено')).toBeVisible()
      }
      await expect(row(reader)).toHaveAccessibleName(/Непрочитанных: 1/)
      await expect(row(reader).getByTitle(/Отправлено|Прочитано/)).toHaveCount(0)
    }

    await send('Встретимся у моста?')
    const first = feed.getByLabel(/^Вы, Встретимся у моста/)
    const mark = first.getByTitle('Отправлено')
    await expect(mark).toBeVisible()
    const before = await first.boundingBox()
    await draft.fill('Черновик')
    await reader.bringToFront()
    await row(reader).click()
    const incoming = reader.getByTestId('message-history').getByLabel(/^Марина, Встретимся у моста/)
    await expect(incoming).toBeVisible()
    await expect(incoming).not.toHaveAttribute('aria-label', /Отправлено|Прочитано/)
    await expect(first).toHaveAttribute('aria-label', /, Прочитано$/)
    await expect(first.getByTitle('Прочитано')).toBeVisible()
    expect(await first.boundingBox()).toEqual(before)
    for (const page of [sender, list]) {
      await expect(row(page)).toHaveAccessibleName(/Встретимся у моста\?, Прочитано$/)
      await expect(row(page).getByTitle('Прочитано')).toBeVisible()
    }
    await expect(draft).toHaveValue('Черновик')
    await button(reader, 'К чатам').click()
    await expect(button(reader, 'Новый чат')).toBeVisible()
    await send('Буду в семь')
    await other.setOffline(true)
    await reader.bringToFront()
    await row(reader).click()
    await expect(feed.getByLabel(/^Вы, Буду в семь,/)).toHaveAttribute('aria-label', /, Прочитано$/)
    await expect(row(list)).toHaveAccessibleName(/Буду в семь, Отправлено$/)
    await other.setOffline(false)
    await list.bringToFront()
    await expect(row(list)).toHaveAccessibleName(/Буду в семь, Прочитано$/)
    await row(list).click()
    await expect(list.getByTestId('message-history').getByTitle('Прочитано')).toHaveCount(2)
    await expect(reader.getByTestId('message-history').getByTitle(/Отправлено|Прочитано/)).toHaveCount(0)
  } finally { await Promise.all([other.close(), reader.close()]) }
})
