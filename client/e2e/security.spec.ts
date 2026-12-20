import { randomBytes } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { invitePair } from './invites'

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
const security = (page: Page) => page.getByRole('button', { name: /^SimpleChat Security/ })
const unread = (page: Page) => security(page).getByLabel(/^Непрочитанных: /)
const single = 'Завершить сессию'
const others = 'Завершить все остальные сессии'

function responseFor(page: Page, method: string, path: string) {
  return page.waitForResponse(response => response.request().method() === method
    && new URL(response.url()).pathname === '/v1' + path, { timeout: 10_000 })
}

type Account = { username: string; password: string }

async function enter(page: Page, account: Account, code?: string) {
  await page.goto('/')
  const field = (label: string) => page.getByLabel(label, { exact: true })
  if (code) {
    await button(page, 'У меня есть приглашение').click()
    await field('Публичное имя').fill(account.username)
    await field('Отображаемое имя').fill('Тест устройств')
  }
  await field('Логин').fill('login_' + account.username)
  // Keep the invite and generated password out of Playwright's fill diagnostics.
  try {
    if (code) await field('Код приглашения').fill(code)
    await field('Пароль').fill(account.password)
  } catch {
    throw new Error('Не удалось заполнить данные для входа')
  }
  const [response] = await Promise.all([
    responseFor(page, 'POST', code ? '/registrations' : '/sessions'),
    button(page, code ? 'Создать аккаунт' : 'Войти').click(),
  ])
  expect(response.status()).toBe(code ? 201 : 200)
  await expect(button(page, 'Новый чат')).toBeVisible()
  return (await response.json()).session_id as string
}

async function settings(page: Page, section: 'Устройства' | 'Журнал безопасности') {
  await button(page, 'Настройки').click()
  await button(page, section).click()
}

async function revoke(page: Page, target: string, password?: string) {
  await button(page, target === 'others' ? others : single).click()
  const [response] = await Promise.all([
    responseFor(page, 'DELETE', '/sessions/' + target),
    button(page, 'Завершить').click(),
  ])
  if (password) {
    expect(response.status()).toBe(403)
    const verify = async (value: string) => {
      try { await page.getByLabel('Текущий пароль', { exact: true }).fill(value) }
      catch { throw new Error('Не удалось заполнить пароль для повторной проверки') }
      const [verified] = await Promise.all([
        responseFor(page, 'POST', '/approvals/revoke'),
        button(page, 'Подтвердить паролем').click(),
      ])
      return verified.status()
    }
    expect(await verify('wrong-password')).toBe(403)
    await expect(page.getByText('Проверьте данные для входа и повторите попытку.')).toBeVisible()
    expect(await verify(password)).toBe(204)
  } else expect(response.status()).toBe(204)
  await expect(page.getByText('Это устройство', { exact: true })).toBeVisible()
  await expect(button(page, single)).toHaveCount(0)
  await button(page, 'Закрыть').click()
}

async function signedOut(page: Page) {
  await expect(button(page, 'Войти')).toBeVisible()
  await expect(button(page, 'Настройки')).toHaveCount(0)
  await expect(security(page)).toHaveCount(0)
}

test('Устройства, журнал и синхронизация системного чата между сессиями', async ({
  browser, baseURL,
}) => {
  test.setTimeout(90_000)
  const [codeC, codeD] = invitePair('C', 'D')
  const account = () => ({
    username: 'test_' + randomBytes(6).toString('hex'), password: randomBytes(24).toString('base64url'),
  })
  const owner = account()
  const options = { baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' as const }
  const primary = await browser.newContext({ ...options, viewport: { width: 390, height: 844 } })
  const shared = await browser.newContext({ ...options, viewport: { width: 1440, height: 900 } })
  const extra = await browser.newContext(options)
  const isolated = await browser.newContext(options)
  try {
    const phone = await primary.newPage()
    const peer = await isolated.newPage()
    const [original] = await Promise.all([enter(phone, owner, codeC), enter(peer, account(), codeD)])
    const desktop = await shared.newPage()
    const target = await enter(desktop, owner)
    const tab = await shared.newPage()
    await tab.goto('/chats')
    for (const page of [phone, desktop, tab]) {
      await expect(unread(page)).toHaveText('1')
    }

    // The second tab reuses the same session. Only the initial registration is unrestricted.
    const [list] = await Promise.all([
      responseFor(tab, 'GET', '/sessions'),
      settings(tab, 'Устройства'),
    ])
    expect(list.status()).toBe(200)
    const { items } = await list.json()
    expect(items).toHaveLength(2)
    const current = items.find((item: { is_current: boolean }) => item.is_current)
    expect(current.session_id).toBe(target)
    expect(Date.parse(current.restricted_until) - Date.parse(current.created_at)).toBe(86_400_000)
    expect(items).toContainEqual(expect.objectContaining({
      session_id: original, is_current: false, ip: null, region: null,
    }))
    await expect(tab.getByText(/^Завершать другие сессии можно с /)).toBeVisible()
    await expect(button(tab, single)).toBeDisabled()
    await expect(button(tab, others)).toBeDisabled()
    await button(tab, 'Закрыть').click()

    // Viewing the journal must not silently acknowledge system chat messages.
    await phone.bringToFront()
    await settings(phone, 'Журнал безопасности')
    await expect(phone.getByRole('button', { name: /^Регистрация/ })).toBeVisible()
    await phone.getByRole('button', { name: /^Новый вход/ }).click()
    await expect(phone.getByText('IP-адрес', { exact: true })).toBeVisible()
    await button(phone, 'Закрыть').click()
    await expect(unread(phone)).toHaveText('1')

    await desktop.bringToFront()
    const [read] = await Promise.all([
      responseFor(desktop, 'PUT', '/security/read'),
      security(desktop).click(),
    ])
    expect(read.status()).toBe(204)
    await expect(desktop).toHaveURL(/\/chats\/security$/)
    await expect(desktop.getByText('Только для чтения', { exact: true })).toBeVisible()
    await expect(desktop.getByLabel('Сообщение', { exact: true })).toHaveCount(0)
    await expect(button(desktop, 'Отправить')).toHaveCount(0)
    await desktop.getByRole('button', { name: /^Новый вход/ }).click()
    await expect(desktop.getByRole('heading', { name: 'Запись журнала' })).toBeVisible()
    await expect(desktop.getByText('IP-адрес', { exact: true })).toBeVisible()
    await button(desktop, 'Закрыть').click()
    for (const page of [desktop, tab, phone]) {
      await expect(security(page)).toBeVisible()
      await expect(unread(page)).toHaveCount(0)
    }

    await phone.bringToFront()
    await settings(phone, 'Устройства')
    await button(phone, single).click()
    await button(phone, 'Отмена').click()
    await expect(button(phone, single)).toBeEnabled()
    await revoke(phone, target)
    // No focus change, reload or API call from the test to force revoked tabs out.
    await Promise.all([signedOut(desktop), signedOut(tab)])
    await expect(unread(phone)).toHaveText('1')

    // Revoke two independent sessions in one action while keeping the owner signed in.
    await tab.close()
    const third = await extra.newPage()
    await Promise.all([enter(desktop, owner), enter(third, owner)])
    await phone.bringToFront()
    await settings(phone, 'Устройства')
    await expect(button(phone, single)).toHaveCount(2)
    // Three new sessions within an hour now require a fresh proof.
    await revoke(phone, 'others', owner.password)
    await Promise.all([signedOut(desktop), signedOut(third)])
    for (const page of [phone, peer]) {
      await page.reload()
      await settings(page, 'Устройства')
      await expect(page.getByText('Это устройство', { exact: true })).toBeVisible()
      await expect(button(page, single)).toHaveCount(0)
      await button(page, 'Закрыть').click()
    }
    await expect(security(phone)).toBeVisible()
    await expect(security(peer)).toHaveCount(0)
  } finally {
    await Promise.all([primary.close(), shared.close(), extra.close(), isolated.close()])
  }
})
