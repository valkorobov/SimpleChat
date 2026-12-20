import { randomBytes } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { button, field, register } from './chat'
import { invitePair } from './invites'

async function fillSecret(page: Page, label: string, value: string) {
  try { await field(page, label).fill(value) }
  catch { throw new Error('Не удалось заполнить поле «' + label + '»') }
}

test('Возобновление заявки, отмена и восстановление по одноразовому коду', async ({ browser, page, baseURL }) => {
  test.setTimeout(90_000)
  const [invite] = invitePair('M', 'N')
  const name = 'recover_' + randomBytes(6).toString('hex')
  const login = 'login_' + name
  const password = randomBytes(22).toString('base64url')
  const replacement = randomBytes(22).toString('base64url')
  const owner = await browser.newContext({
    baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block', viewport: { width: 390, height: 844 },
  })
  try {
    const phone = await owner.newPage()
    await register(phone, invite, name, 'Вера', password)
    await button(phone, 'Настройки').click()
    await button(phone, 'Безопасность').click()
    await button(phone, 'Восстановление доступа').click()
    await button(phone, 'Получить коды').click()
    await fillSecret(phone, 'Текущий пароль', password)
    await button(phone, 'Подтвердить паролем').click()
    const codes = (await field(phone, 'Резервные коды').textContent())?.trim().split(/\s+/) ?? []
    expect(new Set(codes).size).toBe(10)
    await expect(button(phone, 'Активировать коды')).toBeDisabled()
    const saved = phone.getByRole('checkbox', { name: 'Я сохранил коды' })
    await saved.click()
    await expect(saved).toBeChecked()
    await button(phone, 'Активировать коды').click()
    await expect(button(phone, 'Заменить коды')).toBeVisible()

    await page.goto('/')
    await button(page, 'Восстановить доступ').click()
    const start = async () => {
      const username = field(page, 'Приватный логин')
      await username.fill(login)
      await expect(username).toHaveValue(login)
      await button(page, 'Резервный код').click()
      await expect(page.getByText('Контрольная фраза', { exact: true })).toBeVisible()
    }
    const claim = async (value: string) => {
      await fillSecret(page, 'Резервный код', value)
      await button(page, 'Настроить вход').click()
    }
    await start()
    await page.reload()
    await button(page, 'Восстановить доступ').click()
    await page.getByRole('button', { name: /^Продолжить · / }).click()
    await claim(codes[0])
    await expect(field(page, 'Новый пароль')).toBeVisible()
    await button(page, 'Отменить заявку').click()
    await button(page, 'Отменить заявку').click()
    await start()
    await claim(codes[0])
    await expect(page.getByRole('alert')).toContainText('Не удалось подтвердить заявку')
    await claim(codes[1])
    await fillSecret(page, 'Новый пароль', replacement)
    await fillSecret(page, 'Повторите пароль', replacement)
    await expect(button(page, 'Завершить восстановление')).toBeDisabled()
    await page.getByRole('checkbox', { name: 'Я сохранил коды' }).click()
    await button(page, 'Завершить восстановление').click()
    await button(page, 'Перейти ко входу').click()
    await expect(button(phone, 'Войти')).toBeVisible()
    await field(page, 'Логин').fill(login)
    await fillSecret(page, 'Пароль', replacement)
    await button(page, 'Войти').click()
    await expect(button(page, 'Новый чат')).toBeVisible()
  } finally { await owner.close() }
})
