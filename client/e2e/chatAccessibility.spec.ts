import { expect, test, type Locator } from '@playwright/test'
import { button, field } from './chat'
import { openFixture, prepareFixture } from './fixture'

test('Заголовок вкладки описывает текущий способ входа', async ({ page }) => {
  await prepareFixture(page)
  await expect(page).toHaveTitle('Вход в аккаунт · SimpleChat')
  await button(page, 'У меня есть приглашение').click()
  await expect(page).toHaveTitle('Регистрация по приглашению · SimpleChat')
  await button(page, 'Вернуться ко входу').click()
  await button(page, 'Восстановить доступ').click()
  await expect(page).toHaveTitle('Восстановить доступ · SimpleChat')
})

test('Архив и переписка получают фокус и возвращают его на выбранную строку', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await openFixture(page)
  const main = page.getByRole('main')
  const archive = button(page, 'Архив')
  const back = button(page, 'К чатам')
  await expect(main).toBeVisible()
  await archive.press('Enter')
  await expect(back).toBeFocused()
  await expect(main).toBeVisible()
  await expect(page).toHaveTitle('Архив · SimpleChat')
  await page.keyboard.press('Enter')
  await expect(archive).toBeFocused()
  await expect(page).toHaveTitle('Чаты · SimpleChat')

  await page.setViewportSize({ width: 320, height: 568 })
  const search = page.getByRole('searchbox')
  const row = page.getByRole('button', { name: /^Выходные в горах,/ })
  const title = button(page, 'Выходные в горах')
  await search.fill('горах')
  await row.press('Enter')
  await expect(title).toBeFocused()
  await expect(main).toBeVisible()
  await expect(page).toHaveTitle('Переписка · SimpleChat')
  await field(page, 'Сообщение').fill('Черновик')
  await back.press('Enter')
  await expect(row).toBeFocused()
  await expect(search).toHaveValue('горах')
  await page.setViewportSize({ width: 1180, height: 800 })
  await expect(page.getByRole('navigation')).toBeVisible()
  await row.press('Enter')
  await expect(title).toBeFocused()
  await expect(main).toBeVisible()
  await expect(field(page, 'Сообщение')).toHaveValue('Черновик')
  await search.press('Escape')
  await page.getByTestId('security-row').press('Enter')
  await expect(page.locator('#thread-title')).toBeFocused()
  await expect(page).toHaveTitle('Безопасность · SimpleChat')
  await row.click()
  await expect(title).toBeVisible()
  await expect(title).not.toBeFocused()
})

// A computed outline can be completely clipped by the scrollport. Sample the
// actual pixels on each side inside the option, away from the rounded corners.
async function expectVisibleRing(option: Locator) {
  await expect(option).toBeFocused()
  const png = await option.screenshot({ scale: 'css' })
  const edges = await option.evaluate(async (node, data) => {
    const image = new Image()
    image.src = 'data:image/png;base64,' + data
    await image.decode()
    const canvas = document.createElement('canvas')
    const w = canvas.width = image.width
    const h = canvas.height = image.height
    const ctx = canvas.getContext('2d')!
    ctx.drawImage(image, 0, 0)
    const rgb = getComputedStyle(node).outlineColor.match(/\d+/g)!.map(Number)
    const match = (x: number, y: number) => {
      const pixel = ctx.getImageData(x, y, 1, 1).data
      return rgb.every((value, i) => Math.abs(pixel[i] - value) < 3)
    }
    const offsets = [0, 1, 2, 3, 4, 5]
    return [offsets.some(i => match(i, h / 2)), offsets.some(i => match(w - i - 1, h / 2)),
      offsets.some(i => match(w / 2, i)), offsets.some(i => match(w / 2, h - i - 1))]
  }, png.toString('base64'))
  expect(edges).toEqual([true, true, true, true])
}

test('Фокус виден у крайних и единственной подсказки участника, в том числе при правке', async ({ page }) => {
  await page.setViewportSize({ width: 1180, height: 800 })
  await openFixture(page)
  await page.getByRole('button', { name: /^Выходные в горах,/ }).click()
  const input = field(page, 'Сообщение')
  const matches = page.getByRole('button', { name: /^Упомянуть @/ })
  for (const colorScheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme })
    await input.fill('@friend3')
    await expect(matches).toHaveCount(1)
    await button(page, 'Прикрепить файл').press('Shift+Tab')
    await expectVisibleRing(matches)
    await page.keyboard.press('Enter')
    await expect(input).toHaveValue('@friend3 ')
    await expect(input).toBeFocused()
    await input.clear()
  }
  await input.fill('@friend')
  await expect(matches).toHaveCount(3)
  await button(page, 'Прикрепить файл').press('Shift+Tab')
  await expectVisibleRing(matches.last())
  await page.keyboard.press('Shift+Tab')
  await page.keyboard.press('Shift+Tab')
  await expectVisibleRing(matches.first())
  await input.clear()
  await page.getByTestId('message-history').getByLabel(/^Вы, /).last().press('Shift+F10')
  await button(page, 'Изменить').click()
  const editor = field(page, 'Текст сообщения')
  await editor.fill('@friend3')
  await expect(matches).toHaveCount(1)
  await editor.press('Tab')
  await expectVisibleRing(matches)
})

test('После блокировки входящий текст можно скопировать, у удалённого сообщения меню нет', async ({ page }) => {
  const chats = page.waitForResponse('**/v1/chats?include_saved=true')
  await openFixture(page)
  const row = page.getByRole('button', { name: /^Максим Лебедев,/ })
  const history = page.waitForResponse('**/v1/chats/*/messages')
  await row.click()
  const list = await (await chats).json()
  const messages = await (await history).json()
  const [deleted, live] = messages.items.slice(-2)
  Object.assign(deleted, { deleted_at: deleted.created_at, text: '' })
  const chat = list.items.find((item: { chat_id: string }) => item.chat_id === live.chat_id)
  chat.blocked = true
  await page.route('**/v1/chats?include_saved=true', route => route.fulfill({ json: list }))
  await page.route('**/v1/chats/*/messages', route => route.fulfill({ json: messages }))
  await page.goto('/')
  await row.click()
  const menu = (id: string) => page.getByTestId('message-' + id).getByRole('button', { name: 'Меню сообщения' })
  await menu(live.message_id).press('Enter')
  await expect(button(page, 'Скопировать')).toBeVisible()
  await expect(page.getByRole('dialog').getByRole('button', { name: /реакцию|Ответить|Изменить|Удалить/ })).toHaveCount(0)
  await page.keyboard.press('Escape')
  await expect(page.getByTestId('message-' + deleted.message_id)).toContainText('Сообщение удалено')
  await expect(menu(deleted.message_id)).toHaveCount(0)
})

test('Реакция и запись журнала сообщают об изменении состояния', async ({ page }) => {
  await openFixture(page)
  const history = page.waitForResponse('**/v1/chats/*/messages')
  await page.getByRole('button', { name: /^Максим Лебедев,/ }).click()
  const last = (await (await history).json()).items.at(-1)
  let seq = Number(last.updated_seq)
  await page.route('**/v1/messages/' + last.message_id + '/reactions/fire', route => {
    const mine = route.request().method() === 'PUT'
    return route.fulfill({ json: { ...last, updated_seq: String(++seq),
      reactions: [{ emoji_id: 'fire', count: mine ? 2 : 1, mine }] } })
  })
  await button(page, 'Меню сообщения').last().click()
  await button(page, 'Поставить реакцию 🔥').click()
  await expect(button(page, '🔥 2')).toHaveAttribute('aria-pressed', 'true')
  await button(page, '🔥 2').press('Enter')
  await expect(button(page, '🔥 1')).toHaveAttribute('aria-pressed', 'false')
  await button(page, 'Настройки').click()
  await button(page, 'Журнал безопасности').click()
  const entry = page.getByRole('dialog').getByRole('button', { name: /^Новый вход,/ })
  await expect(entry).toHaveAttribute('aria-expanded', 'false')
  await entry.press('Enter')
  await expect(entry).toHaveAttribute('aria-expanded', 'true')
  await expect(page.getByText('192.0.2.5')).toBeVisible()
  await entry.press('Enter')
  await expect(entry).toHaveAttribute('aria-expanded', 'false')
  await expect(page.getByText('192.0.2.5')).toHaveCount(0)
})
