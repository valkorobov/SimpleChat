import { createHmac, randomBytes } from 'node:crypto'
import { test, expect, type CDPSession, type Page } from '@playwright/test'
import { button, field, register } from './chat'
import { invitePair } from './invites'

async function fillSecret(page: Page, label: string, value: string) {
  // Avoid Playwright's automatic inclusion of a fill value in failure logs.
  try { await field(page, label).fill(value) }
  catch { throw new Error('Не удалось заполнить поле «' + label + '»') }
}

async function virtualKey(cdp: CDPSession, transport: 'internal' | 'usb') {
  const { authenticatorId } = await cdp.send('WebAuthn.addVirtualAuthenticator', {
    options: {
      protocol: 'ctap2', transport, hasResidentKey: true, hasUserVerification: true,
      isUserVerified: true, automaticPresenceSimulation: true, defaultBackupEligibility: transport === 'internal',
    },
  })
  return authenticatorId
}

// Standard six-digit TOTP for an ephemeral test account.
function code(secret: string, step: number) {
  const bits = Array.from(secret, c => 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567'.indexOf(c).toString(2).padStart(5, '0')).join('')
  const bytes = Buffer.from((bits.match(/.{8}/g) ?? []).map(value => parseInt(value, 2)))
  const counter = Buffer.alloc(8)
  counter.writeBigUInt64BE(BigInt(step))
  const mac = createHmac('sha1', bytes).update(counter).digest()
  return String((mac.readUInt32BE(mac[mac.length - 1] & 15) & 0x7fffffff) % 1_000_000).padStart(6, '0')
}

test('Ключ доступа, ключ восстановления и возврат к паролю с прежним TOTP', async ({ browserName, page }) => {
  test.skip(browserName !== 'chromium', 'Для виртуальных ключей используется CDP')
  test.setTimeout(120_000)
  await page.setViewportSize({ width: 390, height: 720 })
  const cdp = await page.context().newCDPSession(page)
  await cdp.send('WebAuthn.enable')
  const [invite] = invitePair('O', 'P')
  const password = randomBytes(22).toString('base64url')
  const click = (name: string) => button(page, name).click()
  const confirmKey = () => click('Подтвердить ключом доступа')
  const confirmPassword = async () => {
    await fillSecret(page, 'Текущий пароль', password)
    await click('Подтвердить паролем')
  }
  const name = 'factor_' + randomBytes(6).toString('hex')
  await register(page, invite, name, 'Виктор', password)
  await page.getByRole('button', { name: /^Виктор/ }).click()
  await click('Безопасность')
  const external = await virtualKey(cdp, 'usb')
  await click('Добавить доверенное устройство')
  await field(page, 'Название ключа').fill('Отдельное устройство')
  await confirmPassword()
  await click('Создать ключ восстановления')
  await expect(page.getByRole('heading', { name: 'Отдельное устройство' })).toBeVisible()
  await cdp.send('WebAuthn.removeVirtualAuthenticator', { authenticatorId: external })

  await virtualKey(cdp, 'internal')
  await click('Добавить ключ доступа')
  await field(page, 'Название ключа').fill('Ключ входа')
  await confirmPassword()
  await click('Создать ключ доступа')
  await expect(page.getByRole('heading', { name: 'Ключ входа' })).toBeVisible()
  await button(page, 'Переименовать ключ').first().click()
  await field(page, 'Название ключа').fill('Личный ключ входа')
  await confirmPassword()
  await expect(page.getByRole('heading', { name: 'Личный ключ входа' })).toBeVisible()
  await expect(button(page, 'Отключить пароль')).toHaveCount(0)
  await click('Восстановление доступа')
  await click('Получить коды')
  await confirmKey()
  await page.getByRole('checkbox', { name: 'Я сохранил коды' }).click()
  await click('Активировать коды')
  await expect(button(page, 'Заменить коды')).toBeVisible()
  await click('Безопасность')
  await expect(button(page, 'Отключить пароль')).toBeVisible()

  await click('Подключить TOTP')
  const [response] = await Promise.all([
    page.waitForResponse(res => new URL(res.url()).pathname === '/v1/factors/change'),
    confirmKey(),
  ])
  expect(response.status()).toBe(200)
  const first: string = (await response.json()).secret
  await expect(field(page, 'Код из приложения')).toBeVisible()
  await fillSecret(page, 'Код из приложения', code(first, Math.floor(Date.now() / 30_000)))
  await click('Завершить настройку')
  await click('Заменить TOTP')
  const [replacement] = await Promise.all([
    page.waitForResponse(res => new URL(res.url()).pathname === '/v1/factors/change'),
    confirmKey(),
  ])
  expect(replacement.status()).toBe(200)
  const secret: string = (await replacement.json()).secret
  expect(first !== secret).toBe(true)
  await expect(field(page, 'Код из приложения')).toBeVisible()
  const step = Math.floor(Date.now() / 30_000)
  await fillSecret(page, 'Код из приложения', code(secret, step))
  await click('Завершить настройку')
  await expect(button(page, 'Заменить TOTP')).toBeVisible()
  await click('Отключить пароль')
  await confirmKey()
  await expect(button(page, 'Заменить TOTP')).toHaveCount(0)
  await expect(button(page, 'Включить пароль')).toBeVisible()
  await click('Включить пароль')
  await fillSecret(page, 'Новый пароль', randomBytes(24).toString('base64url'))
  await fillSecret(page, 'Код из прежней записи SimpleChat', code(secret, Math.max(step + 1, Math.floor(Date.now() / 30_000))))
  await confirmKey()
  await expect(button(page, 'Заменить TOTP')).toBeVisible()
  await click('К настройкам')
  await click('Выйти из аккаунта')
  await click('Войти с ключом доступа')
  await expect(button(page, 'Новый чат')).toBeVisible()
})

test('Для входа с паролем нужен свежий код TOTP', async ({ page }) => {
  const [, invite] = invitePair('O', 'P')
  const name = 'totp_' + randomBytes(6).toString('hex')
  const password = randomBytes(24).toString('base64url')
  const click = (name: string) => button(page, name).click()
  await register(page, invite, name, 'Виктор', password)
  await page.getByRole('button', { name: /^Виктор/ }).click()
  await click('Безопасность')
  await click('Подключить TOTP')
  await fillSecret(page, 'Текущий пароль', password)
  const [response] = await Promise.all([
    page.waitForResponse(res => new URL(res.url()).pathname === '/v1/factors/change'),
    click('Подтвердить паролем'),
  ])
  expect(response.status()).toBe(200)
  const secret: string = (await response.json()).secret
  await expect(field(page, 'Код из приложения')).toBeVisible()
  const enrolled = Math.floor(Date.now() / 30_000)
  await fillSecret(page, 'Код из приложения', code(secret, enrolled))
  await click('Завершить настройку')
  await expect(button(page, 'Заменить TOTP')).toBeVisible()
  await click('К настройкам')
  await click('Выйти из аккаунта')
  await field(page, 'Логин').fill('login_' + name)
  await fillSecret(page, 'Пароль', password)
  await click('Войти')
  await expect(field(page, 'Код из приложения')).toBeVisible()
  await expect(button(page, 'Новый чат')).toHaveCount(0)
  await fillSecret(page, 'Код из приложения', code(secret, enrolled))
  await click('Войти')
  await expect(page.getByRole('alert')).toBeVisible()
  await expect(button(page, 'Новый чат')).toHaveCount(0)
  // The account accepts one adjacent time step and rejects the setup step.
  await fillSecret(page, 'Код из приложения', code(secret, Math.max(enrolled + 1, Math.floor(Date.now() / 30_000))))
  await click('Войти')
  await expect(button(page, 'Новый чат')).toBeVisible()
  await page.getByRole('button', { name: /^Виктор/ }).click()
  await click('Безопасность')
  await expect(page.getByText(/^В первые 24 часа после нового входа/)).toBeVisible()
  await expect(button(page, 'Заменить TOTP')).toBeDisabled()
  await expect(button(page, 'Добавить ключ доступа')).toBeDisabled()
  const [status] = await Promise.all([
    page.waitForResponse(res => new URL(res.url()).pathname === '/v1/factors'),
    click('Проверить доступ'),
  ])
  expect(status.status()).toBe(200)
  await expect(button(page, 'Заменить TOTP')).toBeDisabled()
})
