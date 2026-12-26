import { expect, test, type Page } from '@playwright/test'
import { button, expectOneBubble, field } from './chat'
import { openFixture } from './fixture'

async function openGroup(page: Page) {
  await openFixture(page)
  await page.getByRole('button', { name: /^Выходные в горах,/ }).click()
  await expect(field(page, 'Сообщение')).toBeVisible()
}

test('Поиск по чатам передаёт имя только по запросу и сохраняет фильтр', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 568 })
  await openFixture(page)
  const requests: string[] = []
  await page.route('**/v1/profiles/by-username/*', route => {
    requests.push(new URL(route.request().url()).pathname)
    return route.fulfill({ status: 404, json: { code: 'not_found' } })
  })
  const filter = field(page, 'Поиск чатов')
  const lookup = field(page, 'Поиск по имени')
  await filter.fill('@tester')
  await button(page, 'Найти собеседника').click()
  await expect(lookup).toHaveValue('@tester')
  for (const name of ['ab', 'аабб', 'a'.repeat(33)]) {
    await lookup.fill(name)
    await lookup.press('Enter')
    await expect(page.getByRole('alert')).toContainText('от 4 до 32')
  }
  expect(requests).toEqual([])
  await lookup.fill('@tester')
  await lookup.press('Enter')
  await expect(page.getByRole('alert')).toContainText('Пользователь не найден')
  expect(requests).toEqual(['/v1/profiles/by-username/tester'])
  await page.keyboard.press('Escape')
  await expect(filter).toHaveValue('@tester')
})

test('Повторный поиск участника не отправляет приглашение', async ({ page }) => {
  await openGroup(page)
  const invitations: string[] = []
  await page.route('**/v1/chats/*/invites', route => {
    invitations.push(route.request().postDataJSON().account_id)
    return route.fulfill({ status: 201, json: {} })
  })
  await button(page, 'Сведения о чате').click()
  await button(page, 'Пригласить участника').click()
  const lookup = field(page, 'Поиск по имени')
  await lookup.fill('friend4')
  const invite = button(page, 'Пригласить')
  for (let i = 0; i < 2; i++) {
    await Promise.all([page.waitForResponse('**/v1/profiles/by-username/friend4'), lookup.press('Enter')])
    await expect(invite).toBeEnabled()
    await expect(page.getByText(/После вступления участник увидит/)).toBeVisible()
    expect(invitations).toEqual([])
  }
  await invite.press('Enter')
  await expect(button(page, 'Пригласить участника')).toBeVisible()
  expect(invitations).toEqual(['00000000-0000-4000-8000-000000000103'])
})

test('Перетаскивание файла над списком не меняет вложение открытого чата', async ({ page }) => {
  await openGroup(page)
  const uploads: string[] = []
  await page.route('**/v1/uploads', route => {
    uploads.push(route.request().postDataJSON().chat_id)
    return route.fulfill({ status: 413, json: { code: 'too_large' } })
  })
  const dataTransfer = await page.evaluateHandle(() => {
    const data = new DataTransfer()
    data.items.add(new File(['test'], 'пример.txt', { type: 'text/plain' }))
    return data
  })
  const prompt = page.getByText('Отпустите файл, чтобы прикрепить')
  const input = field(page, 'Сообщение')
  await input.fill('Черновик')
  for (const target of [page.getByRole('button', { name: /^Максим Лебедев,/ }), field(page, 'Поиск чатов')]) {
    await input.dispatchEvent('dragover', { dataTransfer })
    await expect(prompt).toBeVisible()
    await target.dispatchEvent('dragover', { dataTransfer })
    await expect(prompt).toHaveCount(0)
    await target.dispatchEvent('drop', { dataTransfer })
    await expect(input).toHaveValue('Черновик')
    expect(uploads).toEqual([])
  }
  await input.dispatchEvent('dragover', { dataTransfer })
  await input.dispatchEvent('drop', { dataTransfer })
  await expect(field(page, 'Подпись')).toHaveValue('Черновик')
  await page.locator('label[for="message-input"]').click()
  await expect(field(page, 'Подпись')).toBeFocused()
  await expect(page.getByText('Не удалось загрузить файл.')).toBeVisible()
  expect(uploads).toEqual([new URL(page.url()).pathname.split('/').pop()])
})

test('Подсказки участников различают загрузку, ошибку и пустой результат', async ({ page }) => {
  await openGroup(page)
  const delayed = Promise.withResolvers<void>()
  await page.route('**/v1/chats/*/members', async route => {
    await delayed.promise
    await route.fulfill({ status: 500, json: { code: 'server_error' } })
  }, { times: 1 })
  const input = field(page, 'Сообщение')
  try {
    await input.fill('Привет @friend1')
    await expect(page.getByText('Загружаем участников группы')).toBeVisible()
  } finally { delayed.resolve() }
  await expect(page.getByText('Не удалось загрузить участников группы.')).toBeVisible()
  await expect(button(page, 'Отправить')).toBeEnabled()
  await button(page, 'Повторить').click()
  const match = button(page, 'Упомянуть @friend1')
  await expect(match).toBeVisible()
  await expect(input).toHaveValue('Привет @friend1')
  await match.click()
  await expect(input).toHaveValue('Привет @friend1 ')
  await input.fill('@no_match')
  const empty = page.getByText(/В группе нет участников с таким именем/)
  await expect(empty).toBeVisible()
  await input.press('Enter')
  await expectOneBubble(page, 'Вы', '@no_match')
  await page.getByTestId('message-history').getByLabel(/^Вы, @no_match,/).press('Shift+F10')
  await button(page, 'Изменить').click()
  const editor = field(page, 'Текст сообщения')
  await editor.fill('@unknown')
  await expect(empty).toBeVisible()
  await editor.fill('@friend1')
  await match.click()
  await expect(editor).toHaveValue('@friend1 ')
})
