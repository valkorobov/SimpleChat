import { randomBytes } from 'node:crypto'
import { expect, test, type Page, type Route } from '@playwright/test'
import { button, field, find, register } from './chat'
import { invitePair } from './invites'
import { prepareFixture } from './fixture'

async function openProfile(page: Page) {
  await button(page, 'Настройки').click()
  await button(page, 'Профиль').click()
}

const owner = {
  account_id: '00000000-0000-4000-8000-000000000001', username: 'usermobile', display_name: 'Алексей Миронов',
  bio: null, profile_version: 7, can_edit_profile: true, can_change_username: true, username_change_available_at: null,
}

async function fixture(page: Page, handle: (route: Route) => Promise<void>) {
  await prepareFixture(page)
  await page.route('**/v1/me/profile', handle)
  await field(page, 'Логин').fill(owner.username)
  await field(page, 'Пароль').fill('local-qa-test-only')
  await button(page, 'Войти').click()
  await openProfile(page)
}

test('Копирование использует сохранённое имя и текущий домен в узком окне', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 568 })
  await page.addInitScript(() => {
    let text = ''
    Object.defineProperty(navigator, 'clipboard', { value: {
      writeText: async (value: string) => { text = value }, readText: async () => text,
    } })
  })
  await fixture(page, route => route.fulfill({ json: owner }))
  await page.addStyleTag({ content: '[role="dialog"] :is(button,input,textarea,[dir]) { font-size: 22px !important }' })
  await field(page, 'Имя для поиска').fill('pending_name')
  await button(page, 'Скопировать ссылку').click()
  await expect(page.getByText('Ссылка скопирована.')).toBeVisible()
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(new URL('/@' + owner.username, page.url()).href)
  await button(page, 'Сменить имя для поиска').click()
  await expect(button(page, 'Сменить на @pending_name')).toBeEnabled()
  const dialog = page.getByRole('dialog')
  expect(await dialog.evaluate(node => node.scrollWidth <= node.clientWidth + 1)).toBe(true)
})

test('Уход с несохранёнными правками требует подтверждения, в том числе с клавиатуры', async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 640 })
  await fixture(page, route => route.fulfill({ json: owner }))
  const bio = field(page, 'О себе')
  await bio.fill('Черновик')
  await page.keyboard.press('Escape')
  await button(page, 'Продолжить правку').click()
  await expect(bio).toHaveValue('Черновик')
  await button(page, 'К настройкам').click()
  await button(page, 'Выйти без сохранения').click()
  await button(page, 'Профиль').click()
  await expect(bio).toHaveValue('')
})

test('Конфликт сохраняет черновик, новая версия отправляется только после сравнения и подтверждения', async ({ page }) => {
  const edits: unknown[] = []
  const other = { ...owner, display_name: 'Лёша', profile_version: 8 }
  const saved = { ...other, bio: 'Читаю', profile_version: 9 }
  await fixture(page, route => {
    if (route.request().method() === 'GET') return route.fulfill({ json: [owner, other, saved][edits.length] })
    edits.push(route.request().postDataJSON())
    return edits.length === 1
      ? route.fulfill({ status: 409, json: { code: 'profile_conflict', profile: other } })
      : route.fulfill({ json: saved })
  })
  await field(page, 'О себе').fill('Читаю')
  await button(page, 'Сохранить').click()
  await expect(page.getByText('Лёша (@usermobile)')).toBeVisible()
  await expect(field(page, 'О себе')).toHaveValue('Читаю')
  await button(page, 'Оставить мои правки').click()
  await expect(field(page, 'Отображаемое имя')).toHaveValue('Лёша')
  expect(edits).toEqual([{ expected_version: 7, bio: 'Читаю' }])
  await button(page, 'Сохранить').click()
  await expect(page.getByText('Изменения сохранены.')).toBeVisible()
  expect(edits[1]).toEqual({ expected_version: 8, bio: 'Читаю' })
})

test('Смена имени после потери ответа проверяется чтением, без повтора PATCH', async ({ page }) => {
  const edits: unknown[] = []
  const saved = { ...owner, username: 'lexa', profile_version: 8,
    username_change_available_at: new Date(Date.now() + 604800_000).toISOString() }
  let disconnected = false
  await fixture(page, route => {
    if (route.request().method() === 'GET') {
      if (disconnected) return route.abort()
      return route.fulfill({ json: edits.length > 1 ? saved : owner })
    }
    edits.push(route.request().postDataJSON())
    if (edits.length === 1) return route.fulfill({ status: 409, json: { code: 'username_taken' } })
    disconnected = true
    return route.abort()
  })
  for (const handle of ['alex', 'lexa']) {
    await field(page, 'Имя для поиска').fill('@' + handle)
    await button(page, 'Сменить имя для поиска').click()
    await button(page, 'Сменить на @' + handle).click()
    if (handle === 'alex') await expect(page.getByText('Это имя недоступно.')).toBeVisible()
  }
  await expect(page.getByText(/^Не удалось проверить, сохранились ли изменения/)).toBeVisible()
  disconnected = false
  await button(page, 'Повторить проверку').click()
  await expect(page.getByText('Имя для поиска изменено.')).toBeVisible()
  await expect(page.getByText('@lexa', { exact: true })).toBeVisible()
  await expect(page.getByText(/^Сменить имя для поиска можно с /)).toBeVisible()
  expect(edits).toEqual([{ expected_version: 7, username: 'alex' }, { expected_version: 7, username: 'lexa' }])
})

test('При выключенной записи профиль доступен только для чтения', async ({ page }) => {
  await fixture(page, route => route.fulfill({ json: { ...owner, bio: 'Читаю', can_edit_profile: false, can_change_username: false } }))
  await expect(page.getByText('Читаю', { exact: true })).toBeVisible()
  await expect(field(page, 'О себе')).toHaveCount(0)
  await expect(field(page, 'Имя для поиска')).toHaveCount(0)
  await expect(field(page, 'Отображаемое имя')).toHaveCount(0)
})

test('Смена имени сохраняет чат, а новая ссылка открывает актуальную карточку', async ({
  page: maria, browser, baseURL,
}) => {
  test.skip(process.env.SIMPLECHAT_E2E_PROFILE_EDIT !== '1', 'Requires profile editing and renaming enabled')
  const [a, b] = invitePair('PA', 'PB')
  const suffix = randomBytes(6).toString('hex')
  const old = 'maria_' + suffix
  const next = 'masha_' + suffix
  const peer = 'boris_' + suffix
  const password = randomBytes(24).toString('base64url')
  const context = await browser.newContext({ baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' })
  try {
    const boris = await context.newPage()
    await Promise.all([register(maria, a, old, 'Мария', password), register(boris, b, peer, 'Борис')])
    await button(boris, 'Новый чат').click()
    await find(boris, old)
    await button(boris, 'Открыть чат').click()
    await expect(boris).toHaveURL(/\/chats\/[0-9a-f-]{36}$/)
    const url = boris.url()
    const row = boris.getByTestId('chat-row-' + url.split('/').pop())
    await field(boris, 'Сообщение').fill('До смены имени')
    await button(boris, 'Отправить').click()
    await expect(row).toHaveAccessibleName(/^Мария, /)

    await openProfile(maria)
    const bio = 'Занимаюсь фотографией'
    await field(maria, 'Отображаемое имя').fill('Маша')
    await field(maria, 'О себе').fill(bio)
    await button(maria, 'Сохранить').click()
    await expect(maria.getByText('Изменения сохранены.')).toBeVisible()
    await field(maria, 'Имя для поиска').fill('@' + next.toUpperCase())
    await button(maria, 'Сменить имя для поиска').click()
    await expect(maria.getByText('Сменить @' + old + ' на @' + next + '?')).toBeVisible()
    await button(maria, 'Сменить на @' + next).click()
    await expect(maria.getByText('Имя для поиска изменено.')).toBeVisible()
    await expect(maria.getByText(/^Сменить имя для поиска можно с /)).toBeVisible()

    await expect(row).toHaveAccessibleName(/^Маша, /, { timeout: 20_000 })
    await expect(boris).toHaveURL(url)
    await boris.goto('/@' + old)
    await expect(boris.getByText('Имя недоступно.', { exact: true })).toBeVisible()
    await boris.goto('/@' + next)
    const card = boris.getByRole('dialog', { name: 'Профиль' })
    await expect(card.getByText(bio)).toBeVisible()
    await card.getByRole('button', { name: 'Открыть чат' }).click()
    await expect(boris).toHaveURL(url)
    await expect(boris.getByTestId('message-history').getByText('До смены имени')).toBeVisible()

    await button(maria, 'К настройкам').click()
    await button(maria, 'Выйти из аккаунта').click()
    await expect(button(maria, 'Войти')).toBeVisible()
    await maria.goto('/@' + next)
    await field(maria, 'Логин').fill('login_' + old)
    try { await field(maria, 'Пароль').fill(password) }
    catch { throw new Error('Не удалось заполнить пароль') }
    await button(maria, 'Войти').click()
    const ownCard = maria.getByRole('dialog', { name: 'Профиль' })
    await expect(ownCard.getByText(bio)).toBeVisible()
    await expect(ownCard.getByText('@' + next, { exact: true })).toBeVisible()
    await expect(button(maria, 'Открыть чат')).toHaveCount(0)
    await button(maria, 'Закрыть').click()
    await maria.getByTestId('chat-row-' + url.split('/').pop()).click()
    await expect(maria).toHaveURL(url)
    await expect(maria.getByTestId('message-history').getByText('До смены имени')).toBeVisible()
  } finally { await context.close() }
})
