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

test('Перед открытием чата имя проверяется повторно, сбой сервера отличается от освобождения имени', async ({ page }) => {
  await openFixture(page)
  const opens: string[] = []
  await page.route('**/v1/chats/direct', route => {
    opens.push(route.request().postDataJSON().account_id)
    return route.fulfill({ status: 403, json: { code: 'blocked' } })
  })
  await button(page, 'Новый чат').click()
  await field(page, 'Поиск по имени').fill('friend4')
  await button(page, 'Найти').click()
  await expect(button(page, 'Открыть чат')).toBeEnabled()
  let status = 503
  await page.route('**/v1/profiles/by-username/friend4', route => route.fulfill({ status, json: {
    code: status === 503 ? 'service_unavailable' : 'profile_not_found',
  } }))
  await button(page, 'Открыть чат').click()
  await expect(page.getByRole('alert')).toContainText('Не удалось загрузить профиль')
  await expect(button(page, 'Открыть чат')).toHaveCount(0)
  status = 404
  await page.goto('/@FRIEND4')
  await expect(page.getByRole('alert')).toContainText('Имя недоступно')
  expect(opens).toEqual([])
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

test('Новому владельцу имени нужно подтвердить приглашение отдельно', async ({ page }) => {
  await openGroup(page)
  let owner = { account_id: '00000000-0000-4000-8000-000000000103', username: 'friend4', display_name: 'Первый' }
  const invited: string[] = []
  await page.route('**/v1/profiles/by-username/friend4', route => route.fulfill({ json: owner }))
  await page.route('**/v1/chats/*/invites', route => {
    invited.push(route.request().postDataJSON().account_id)
    return route.fulfill({ status: 201, json: {} })
  })
  await button(page, 'Сведения о чате').click()
  await button(page, 'Пригласить участника').click()
  await field(page, 'Поиск по имени').fill('friend4')
  await button(page, 'Найти').click()
  await expect(page.getByText('Первый', { exact: true })).toBeVisible()
  owner = { ...owner, display_name: 'Второй', account_id: '00000000-0000-4000-8000-000000000109' }
  await button(page, 'Пригласить').click()
  await expect(page.getByRole('alert')).toContainText('другой владелец')
  await expect(page.getByText('Второй', { exact: true })).toBeVisible()
  expect(invited).toEqual([])
  await button(page, 'Пригласить').click()
  await expect(button(page, 'Пригласить участника')).toBeVisible()
  expect(invited).toEqual([owner.account_id])
})

test('Старое упоминание открывает профиль по UUID, текст рядом остаётся текстом', async ({ page }) => {
  await openGroup(page)
  const input = field(page, 'Сообщение')
  await input.fill('Привет @friend1')
  await button(page, 'Упомянуть @friend1').click()
  await input.press('End')
  await input.pressSequentially('и @friend1!')
  await button(page, 'Отправить').click()
  const link = page.getByTestId('message-history').getByRole('button', { name: '@friend1', exact: true })
  await expect(link).toHaveCount(1)
  const lookups: string[] = []
  await page.route('**/v1/profiles/**', route => {
    const path = new URL(route.request().url()).pathname
    if (path.endsWith('/avatar')) return route.fallback()
    lookups.push(path)
    return route.fulfill({ json: { account_id: path.split('/').pop(),
      username: 'updated', display_name: 'Новое имя', bio: 'Уже после смены имени' } })
  })
  await link.click()
  await expect(page.getByRole('dialog').getByText('@updated')).toBeVisible()
  expect(lookups).toEqual(['/v1/profiles/00000000-0000-4000-8000-000000000100'])
})

test('После смены имени в группе Web оставляет черновик и предлагает новый выбор', async ({ page }) => {
  await openGroup(page)
  const input = field(page, 'Сообщение')
  await input.fill('Привет @friend1')
  await button(page, 'Упомянуть @friend1').click()
  await page.route('**/v1/chats/*/members', route => route.fulfill({ json: { items: [], invites: [] } }))
  await button(page, 'Отправить').click()
  await expect(page.getByText(/Участник вышел из группы или сменил имя/)).toBeVisible()
  await expect(input).toHaveValue('Привет @friend1 ')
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
