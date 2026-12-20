import { randomBytes } from 'node:crypto'
import { test, expect, type Page } from '@playwright/test'
import { button, field, register } from './chat'
import { invitePair } from './invites'

test('Одобрение нового входа и экстренная защита аккаунта', async ({ browserName, browser, page, baseURL }) => {
  test.skip(browserName !== 'chromium', 'Для виртуального доверенного ключа используется CDP')
  test.setTimeout(120_000)
  const cdp = await page.context().newCDPSession(page)
  await cdp.send('WebAuthn.enable')
  await cdp.send('WebAuthn.addVirtualAuthenticator', {
    options: { protocol: 'ctap2', transport: 'usb', hasResidentKey: true, hasUserVerification: true,
      isUserVerified: true, automaticPresenceSimulation: true, defaultBackupEligibility: false },
  })
  const [code] = invitePair('Q', 'R')
  const password = randomBytes(22).toString('base64url')
  const name = 'approval_' + randomBytes(5).toString('hex')
  const click = (label: string) => button(page, label).click()
  const enter = async (target: Page, label: string) => {
    try { await field(target, label).fill(password) }
    catch { throw new Error('Не удалось заполнить поле пароля') }
  }
  const confirm = async () => {
    await enter(page, 'Текущий пароль')
    await click('Подтвердить паролем')
  }
  const login = async (target: Page) => {
    await target.goto('/')
    await field(target, 'Логин').fill('login_' + name)
    await enter(target, 'Пароль')
    await button(target, 'Войти').click()
  }
  const approve = async () => {
    await page.bringToFront()
    await click('Подтвердить запрос')
    await click('Подтвердить доверенным ключом')
    await expect(button(page, 'Подтвердить запрос')).toHaveCount(0)
    await expect(page.getByText('Запрос подтверждён.')).toBeVisible()
  }
  await register(page, code, name, 'Вера', password)
  await page.getByRole('button', { name: /^Вера/ }).click()
  await click('Безопасность')
  await click('Добавить доверенное устройство')
  await field(page, 'Название ключа').fill('Личный ключ')
  await confirm()
  await click('Создать ключ восстановления')
  await expect(page.getByRole('heading', { name: 'Личный ключ' })).toBeVisible()
  await click('Восстановление доступа')
  await click('Получить коды')
  await confirm()
  await page.getByRole('checkbox', { name: 'Я сохранил коды' }).click()
  await click('Активировать коды')
  await expect(button(page, 'Заменить коды')).toBeVisible()
  await click('Безопасность')
  const fresh = await browser.newContext({ baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' })
  try {
    const limited = await fresh.newPage()
    await login(limited)
    await limited.getByRole('button', { name: /^Вера/ }).click()
    await button(limited, 'Безопасность').click()
    await expect(button(limited, 'Изменить пароль')).toBeDisabled()
    await button(limited, 'Запросить снятие ограничений').click()
    await expect(limited.getByText('Снять ограничения здесь')).toBeVisible()
    await approve()
    await limited.bringToFront()
    await expect(button(limited, 'Изменить пароль')).toBeEnabled()
    await button(limited, 'К настройкам').click()
    await button(limited, 'Выйти из аккаунта').click()
    await expect(button(limited, 'Войти')).toBeVisible()
  } finally { await fresh.close() }
  await page.bringToFront()
  await click('Включить подтверждение входа')
  await confirm()
  await expect(button(page, 'Отключить подтверждение входа')).toBeVisible()
  const other = await browser.newContext({ baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' })
  try {
    const applicant = await other.newPage()
    await login(applicant)
    await expect(applicant.getByText('Ждём подтверждения входа')).toBeVisible()
    await expect(button(applicant, 'Новый чат')).toHaveCount(0)
    expect((await other.cookies()).some(cookie => cookie.name.endsWith('sc-access'))).toBe(false)
    await approve()
    await applicant.bringToFront()
    await expect(button(applicant, 'Новый чат')).toBeVisible()
    await applicant.getByRole('button', { name: /^Вера/ }).click()
    await button(applicant, 'Безопасность').click()
    await expect(button(applicant, 'Изменить пароль')).toBeEnabled()
    await page.bringToFront()
    await click('Мой аккаунт взломан')
    await confirm()
    await expect(page.getByText('Проверка безопасности')).toBeVisible()
    await page.getByRole('checkbox', { name: /Проверено · Проверить ключи/ }).click()
    await expect(page.getByText('Осталось шагов · 3')).toBeVisible()
    await click('Безопасность')
    await click('Мой аккаунт взломан')
    await expect(page.getByText('Осталось шагов · 3')).toBeVisible()
    await applicant.bringToFront()
    await expect(button(applicant, 'Войти')).toBeVisible({ timeout: 15_000 })
    await page.bringToFront()
    await page.reload()
    await expect(button(page, 'Новый чат')).toBeVisible()
    await page.getByRole('button', { name: /^Вера/ }).click()
    await click('Безопасность')
    await click('Мой аккаунт взломан')
    await expect(page.getByText('Осталось шагов · 3')).toBeVisible()
    await expect(button(page, 'Закончить проверку')).toBeDisabled()
    for (const [index, label] of ['Проверить пароль', 'Проверить доверенные контакты', 'Заменить и сохранить'].entries()) {
      await page.getByRole('checkbox', { name: 'Проверено · ' + label }).click()
      await expect(page.getByText('Осталось шагов · ' + (2 - index))).toBeVisible()
    }
    await click('Закончить проверку')
    await click('К настройкам')
    await click('Журнал безопасности')
    await expect(page.getByRole('button', { name: /^Проверка безопасности завершена/ })).toBeVisible()
  } finally { await other.close() }
})
