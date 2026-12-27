import { randomBytes, randomUUID } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { button, field, register } from './chat'
import { openFixture } from './fixture'
import { invitePair } from './invites'

const section = 'Приглашения в SimpleChat'
const submit = 'Создать аккаунт'
const invalid = 'Приглашение недействительно или больше недоступно.'

async function open(page: Page) {
  await page.bringToFront()
  await expect(button(page, 'Новый чат')).toBeVisible()
  await button(page, 'Настройки').click()
  await expect(page.getByRole('dialog')).toBeVisible()
  await button(page, section).click()
}

async function fillRegistration(page: Page, code: string, name: string) {
  await field(page, 'Логин').fill('login_' + name)
  await field(page, 'Публичное имя').fill(name)
  await field(page, 'Отображаемое имя').fill(name)
  try {
    await field(page, 'Код приглашения').fill(code)
    await field(page, 'Пароль').fill(randomBytes(24).toString('base64url'))
  } catch {
    throw new Error('Не удалось заполнить данные регистрации')
  }
}

test('Ссылка только открывает регистрацию. Отмена очищает код и ID', async ({ page }) => {
  const id = randomUUID()
  const requests: (string | undefined)[] = []
  await page.route('**/v1/registrations', route => {
    requests.push(route.request().postDataJSON().invite_id)
    return route.fulfill({ status: 400, json: { code: 'invalid_invite' } })
  })
  await page.goto('/invite/' + id)
  await expect(field(page, 'Код приглашения')).toHaveValue('')
  await fillRegistration(page, 'test-only', 'guest_one')
  expect(requests).toEqual([])
  await button(page, submit).click()
  await expect(page.getByText(invalid)).toBeVisible()
  expect(requests).toEqual([id])
  await button(page, 'Вернуться ко входу').click()
  await expect(page).toHaveURL('/')
  await button(page, 'У меня есть приглашение').click()
  await expect(field(page, 'Код приглашения')).toHaveValue('')
  await fillRegistration(page, 'fresh-code', 'guest_two')
  await button(page, submit).click()
  await expect(page.getByText(invalid)).toBeVisible()
  expect(requests).toEqual([id, undefined])
})

test('После потери ответа регистрации клиент предлагает войти и не повторяет запрос', async ({ page }) => {
  let attempts = 0
  await page.route('**/v1/registrations', route => {
    attempts++
    return route.abort()
  })
  await page.goto('/invite/' + randomUUID())
  await fillRegistration(page, 'test-only', 'guest_one')
  await button(page, submit).click()
  await expect(page.getByText(/^Не удалось подтвердить регистрацию/)).toBeVisible()
  expect(attempts).toBe(1)
})

test('Переход между приглашениями в одной вкладке сбрасывает предыдущую форму', async ({ page }) => {
  const first = randomUUID()
  const next = randomUUID()
  await page.goto('/invite/' + first)
  await fillRegistration(page, 'test-only', 'guest_one')
  await page.evaluate(id => {
    history.pushState(history.state, '', '/invite/' + id)
    dispatchEvent(new PopStateEvent('popstate', { state: history.state }))
  }, next)
  await expect(field(page, 'Код приглашения')).toHaveValue('')
  await expect(field(page, 'Пароль')).toHaveValue('')
  await expect(field(page, 'Логин')).toHaveValue('')
  await fillRegistration(page, 'second-code', 'guest_two')
  await page.route('**/v1/registrations', route => route.fulfill({ status: 400, json: { code: 'invalid_invite' } }))
  const attempt = page.waitForRequest('**/v1/registrations')
  await button(page, submit).click()
  expect((await attempt).postDataJSON().invite_id).toBe(next)
})

test('Отзыв права без сети закрывает форму при подключении, команды не отправляются', async ({ page }) => {
  await openFixture(page)
  let allowed = true
  let writes = 0
  await page.route('**/v1/invites**', route => {
    if (route.request().method() !== 'GET') writes++
    if (route.request().url().endsWith('/access')) return route.fulfill({ json: allowed ? {
      role: 'delegate', issuance_enabled: true, policy_version: 1, quota: 5,
      used: 0, reserved: 0, available: 5, next_expiry: null,
    } : { role: 'none' } })
    return route.fulfill({ json: { items: [], next_cursor: null } })
  })
  await open(page)
  await button(page, 'Создать приглашение').click()
  await field(page, 'Количество мест').fill('2')
  await page.context().setOffline(true)
  try {
    await expect(page.getByText('Для управления приглашениями подключитесь к сети.')).toBeVisible()
    await expect(button(page, 'Выпустить')).toHaveCount(0)
    allowed = false
  } finally { await page.context().setOffline(false) }
  await expect(button(page, 'Выйти из аккаунта')).toBeVisible()
  await expect(button(page, section)).toHaveCount(0)
  await expect(button(page, 'Выпустить')).toHaveCount(0)
  expect(writes).toBe(0)
})

test('Закрытие при выпуске последнего места сохраняет сверку без повторного POST', async ({ page }) => {
  await openFixture(page)
  let issued = false
  let posts = 0
  let requestId = ''
  const release = Promise.withResolvers<void>()
  const invite = {
    invite_id: randomUUID(), issuer_id: randomUUID(), issuer_username: 'usermobile',
    max_uses: 1, uses: 0, status: 'active', created_at: new Date().toISOString(),
    expires_at: new Date(Date.now() + 86_400_000).toISOString(), revoked_at: null,
  }
  await page.route('**/v1/invites**', async route => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.pathname.endsWith('/access')) return route.fulfill({ json: {
      role: 'delegate', issuance_enabled: !issued, policy_version: 1, quota: 1,
      used: 0, reserved: +issued, available: issued ? 0 : 1, next_expiry: null,
    } })
    if (request.method() === 'POST') {
      posts++
      requestId = request.postDataJSON().request_id
      issued = true
      await release.promise
      return route.abort()
    }
    const found = issued && url.searchParams.get('request_id') === requestId
    return route.fulfill({ json: { items: found ? [invite] : [], next_cursor: null } })
  })
  await open(page)
  await button(page, 'Создать приглашение').click()
  await button(page, 'Выпустить').click()
  try {
    await expect.poll(() => issued).toBe(true)
    await button(page, 'Закрыть').click()
    await expect(page.getByRole('dialog')).toHaveCount(0)
  } finally { release.resolve() }
  await open(page)
  await expect(page.getByText(/^Приглашение создано, но код потерян/)).toBeVisible()
  await expect(button(page, 'Отозвать приглашение')).toBeVisible()
  await expect(page.getByTestId('service-invite-code')).toHaveCount(0)
  expect(posts).toBe(1)
})

// This scenario changes the global policy. Only run it on a disposable test stack.
test('Делегирование, две активации, возврат места, пауза и отзыв права', async ({
  page: admin, browser, baseURL,
}) => {
  test.skip(process.env.SIMPLECHAT_E2E_INVITE_ADMIN !== '1', 'Requires an isolated installation with a test admin')
  test.setTimeout(120_000)
  const login = process.env.SIMPLECHAT_E2E_ADMIN_LOGIN
  const password = process.env.SIMPLECHAT_E2E_ADMIN_PASSWORD
  if (!password || !login) throw new Error('Задайте данные входа администратора тестового стенда')
  const suffix = randomBytes(5).toString('hex')
  const name = 'host_' + suffix
  const [signup, wrong] = invitePair('HOST', 'WRONG')
  const newPage = () => browser.newPage({ baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' })
  const host = await newPage()
  const guest = await newPage()
  const second = await newPage()
  try {
    await host.setViewportSize({ width: 375, height: 750 })
    await register(host, signup, name, 'Мария')
    await admin.goto('/')
    await field(admin, 'Логин').fill(login)
    try { await field(admin, 'Пароль').fill(password) }
    catch { throw new Error('Не удалось заполнить пароль тестового администратора') }
    await button(admin, 'Войти').click()
    await open(admin)
    await button(admin, 'Права и квоты').click()
    await field(admin, 'Имя для поиска').fill('@' + name)
    await button(admin, 'Найти').click()
    await field(admin, 'Лимит мест').fill('5')
    await button(admin, 'Выдать право').click()
    await expect(admin.getByText('Право выдано')).toBeVisible()

    await open(host)
    await expect(host.getByText('Свободно 5 из 5')).toBeVisible()
    await expect(button(host, 'Права и квоты')).toHaveCount(0)
    await button(host, 'Создать приглашение').click()
    await field(host, 'Количество мест').fill('3')
    await button(host, 'Выпустить').click()
    const url = await host.getByTestId('service-invite-link').innerText()
    const code = await host.getByTestId('service-invite-code').innerText()
    const id = new URL(url).pathname.split('/').at(-1)!
    expect(new URL(url).origin).toBe(new URL(baseURL!).origin)
    expect(url.endsWith('/invite/' + id) && !url.includes(code)).toBeTruthy()
    await button(host, 'Готово').click()
    await expect(host.getByTestId('service-invite-code')).toHaveCount(0)
    await expect(host.getByText('В резерве 3')).toBeVisible()
    await guest.goto(url)
    await fillRegistration(guest, wrong, 'first_' + suffix)
    await button(guest, submit).click()
    await expect(guest.getByText(invalid)).toBeVisible()
    await fillRegistration(guest, code, 'first_' + suffix)
    await button(guest, submit).click()
    await expect(button(guest, 'Новый чат')).toBeVisible()
    await guest.goto(url)
    await expect(button(guest, 'Новый чат')).toBeVisible()
    await register(second, code, 'second_' + suffix, 'Борис')
    await host.bringToFront()
    await expect(host.getByText('Использовано 2')).toBeVisible()
    await expect(host.getByText('В резерве 1')).toBeVisible()
    const item = 'Приглашение ' + id.slice(0, 8)
    await button(host, item).click()
    await expect(button(host, 'Активации')).toHaveCount(0)
    await button(host, 'Отозвать приглашение').click()
    await button(host, 'Подтвердить отзыв').click()
    await expect(host.getByText('Отозвано', { exact: true })).toBeVisible()
    await host.reload()
    await open(host)
    await expect(host.getByText('Свободно 3 из 5')).toBeVisible()

    // Let Identity commit a new invitation, then drop the response. The
    // client may look up its request ID but must never retry the issuance.
    let attempts = 0
    await host.route('**/v1/invites', async route => {
      if (route.request().method() !== 'POST') return route.continue()
      attempts++
      const response = await route.fetch()
      expect(response.status()).toBe(201)
      await response.dispose()
      await route.abort()
    })
    await button(host, 'Создать приглашение').click()
    await button(host, 'Выпустить').click()
    await expect(host.getByText(/^Приглашение создано, но код потерян/)).toBeVisible()
    await expect(host.getByTestId('service-invite-code')).toHaveCount(0)
    await button(host, 'Отозвать приглашение').click()
    await button(host, 'Подтвердить отзыв').click()
    await expect(host.getByText(/· Отозвано$/)).toBeVisible()
    await button(host, 'Готово').click()
    await expect(host.getByText('Свободно 3 из 5')).toBeVisible()
    expect(attempts).toBe(1)
    await host.unroute('**/v1/invites')

    await admin.bringToFront()
    await button(admin, 'Назад').click()
    await button(admin, item).click()
    await button(admin, 'Активации').click()
    for (const prefix of ['first_', 'second_']) {
      await expect(admin.getByText('@' + prefix + suffix)).toBeVisible()
    }
    await button(admin, item).click()
    await host.bringToFront()
    await button(host, 'Создать приглашение').click()
    await button(host, 'Выпустить').click()
    const openLink = await host.getByTestId('service-invite-link').innerText()
    const openId = new URL(openLink).pathname.split('/').at(-1)!
    await admin.bringToFront()
    await button(admin, 'Приглашение ' + openId.slice(0, 8)).click()
    await button(admin, 'Отозвать приглашение').click()
    await button(admin, 'Подтвердить отзыв').click()
    await host.bringToFront()
    await expect(host.getByText(/· Отозвано$/)).toBeVisible()
    await expect(host.getByTestId('service-invite-code')).toHaveCount(0)
    await button(host, 'Готово').click()
    await admin.bringToFront()
    await button(admin, 'Приостановить выпуск новых приглашений').click()
    await button(admin, 'Приостановить').click()
    try {
      await expect(button(admin, 'Возобновить выпуск')).toBeVisible()
      await host.bringToFront()
      await expect(host.getByText(/^Выпуск новых приглашений приостановлен/)).toBeVisible()
    } finally {
      await admin.bringToFront()
      await button(admin, 'Возобновить выпуск').click()
      await button(admin, 'Возобновить').click()
      await expect(button(admin, 'Приостановить выпуск новых приглашений')).toBeVisible()
    }
    await button(admin, 'Права и квоты').click()
    await field(admin, 'Имя для поиска').fill(name)
    await button(admin, 'Найти').click()
    await button(admin, 'Отозвать право').click()
    await button(admin, 'Подтвердить отзыв').click()
    await expect(admin.getByText('Право отозвано')).toBeVisible()
    await host.bringToFront()
    await expect(host.getByText('Свободно 3 из 5')).toHaveCount(0)
    await expect(button(host, section)).toHaveCount(0)
    await admin.bringToFront()
    await button(admin, 'Назад').click()
    await button(admin, 'История действий').click()
    await expect(admin.getByText(/^Отозвано право приглашать/).first()).toBeVisible()

    // Replace the session in a second tab while the audit is open.
    const other = await admin.context().newPage()
    await other.goto('/')
    await expect(button(other, 'Новый чат')).toBeVisible()
    await button(other, 'Настройки').click()
    await button(other, 'Выйти из аккаунта').click()
    await expect(button(admin, 'Войти')).toBeVisible()
    await expect(admin.getByText(/^Отозвано право приглашать/)).toHaveCount(0)
    await register(other, wrong, 'other_' + suffix, 'Анна')
    await admin.bringToFront()
    await expect(button(admin, 'Новый чат')).toBeVisible()
    const access = admin.waitForResponse('**/v1/invites/access')
    await button(admin, 'Настройки').click()
    expect((await (await access).json()).role).toBe('none')
    await expect(button(admin, section)).toHaveCount(0)
  } finally {
    await Promise.all([host, guest, second].map(page => page.close()))
  }
})
