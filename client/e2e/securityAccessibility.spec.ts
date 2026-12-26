import { expect, test, type Page } from '@playwright/test'
import { button, field } from './chat'
import { openFixture } from './fixture'

async function openSecurity(page: Page) {
  await openFixture(page)
  await button(page, 'Настройки').press('Enter')
  await button(page, 'Безопасность').press('Enter')
}

test('Отмена и Escape возвращают фокус к выбранной сессии даже при совпадающих названиях', async ({ page }) => {
  await openFixture(page)
  await page.route('**/v1/sessions', route => {
    const now = new Date().toISOString()
    return route.fulfill({ json: { server_time: now, items: ['iPhone', 'Firefox', 'Safari'].map((name, index) => ({
      session_id: '00000000-0000-4000-8000-00000000000' + (index + 2), is_current: index === 0,
      client: index ? 'web' : 'ios', os: index ? 'macOS' : 'iOS', version: '1.0', device_name: name,
      created_at: now, last_user_activity_at: now, restricted_until: null,
    })) } })
  })
  await button(page, 'Настройки').press('Enter')
  await button(page, 'Устройства').press('Enter')
  const end = button(page, 'Завершить сессию').nth(1)
  for (const key of ['Enter', 'Escape']) {
    await end.press('Enter')
    await expect(button(page, 'Отмена')).toBeFocused()
    await expect(page.getByText('Safari', { exact: true })).toBeVisible()
    await page.keyboard.press(key)
    await expect(end).toBeFocused()
  }
  await page.route('**/v1/sessions/*', route => route.request().method() === 'DELETE'
    ? route.fulfill({ status: 403, json: { code: 'reauth_required' } })
    : route.fallback())
  await end.press('Enter')
  await button(page, 'Завершить').press('Enter')
  await expect(field(page, 'Текущий пароль')).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(button(page, 'Отмена')).toBeFocused()
  await button(page, 'Назад').press('Enter')
  await expect(end).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(button(page, 'Устройства')).toBeFocused()
})

test('Настройка TOTP переводит фокус к следующему полю и возвращается по одному шагу', async ({ page }) => {
  await openSecurity(page)
  const start = button(page, 'Подключить TOTP')
  const password = field(page, 'Текущий пароль')
  await start.press('Enter')
  await expect(password).toBeFocused()
  await page.locator('label').filter({ hasText: 'Текущий пароль' }).click()
  await expect(password).toBeFocused()
  await password.fill('local-qa-test-only')
  await button(page, 'Подтвердить паролем').press('Enter')
  await expect(field(page, 'Код из приложения')).toBeFocused()
  await page.locator('label').filter({ hasText: 'Код из приложения' }).click()
  await expect(field(page, 'Код из приложения')).toHaveAttribute('autocomplete', 'one-time-code')
  await expect(field(page, 'Код из приложения')).toHaveAttribute('inputmode', 'numeric')
  await page.keyboard.press('Escape')
  await expect(password).toBeFocused()
  await expect(password).toHaveValue('')
  await page.keyboard.press('Escape')
  await expect(start).toBeFocused()
})

test('Сохранение резервных кодов подтверждается и отменяется пробелом или нажатием подписи', async ({ page }) => {
  await openSecurity(page)
  await button(page, 'Восстановление доступа').press('Enter')
  const issue = button(page, 'Получить коды')
  await issue.press('Enter')
  const password = field(page, 'Текущий пароль')
  await expect(password).toBeFocused()
  await password.fill('local-qa-test-only')
  await button(page, 'Подтвердить паролем').press('Enter')
  const saved = page.getByRole('checkbox', { name: 'Я сохранил коды' })
  const activate = button(page, 'Активировать коды')
  await expect(saved).toBeFocused()
  await expect(saved).not.toBeChecked()
  await expect(activate).toBeDisabled()
  await page.keyboard.press('Space')
  await expect(saved).toBeChecked()
  await expect(activate).toBeEnabled()
  await page.keyboard.press('Space')
  await expect(saved).not.toBeChecked()
  await expect(activate).toBeDisabled()
  await page.getByText('Я сохранил коды', { exact: true }).click()
  await expect(saved).toBeChecked()
  await page.keyboard.press('Escape')
  await expect(issue).toBeFocused()
})

test('Проверка безопасности сохраняет шаг один раз и удерживает фокус до ответа сервера', async ({ page }) => {
  await openSecurity(page)
  let done = [0]
  const writes: number[][] = []
  let release!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  await page.route('**/v1/approvals/review', async route => {
    if (route.request().method() === 'GET') return route.fulfill({ json: { id: 'review', done } })
    const next = route.request().postDataJSON().done
    writes.push(next)
    await pending
    done = next
    return route.fulfill({ status: 204 })
  })
  await button(page, 'Мой аккаунт взломан').press('Enter')
  const boxes = page.getByRole('checkbox')
  await expect(boxes).toHaveCount(4)
  await expect(boxes.first()).toBeChecked()
  const step = boxes.nth(1)
  await expect(step).not.toBeChecked()
  await step.press('Space')
  try {
    await expect(step).toHaveAttribute('aria-busy', 'true')
    await expect(step).toBeDisabled()
    await expect(step).toBeFocused()
    await page.keyboard.press('Space')
  } finally { release() }
  await expect(step).toBeEnabled()
  await expect(step).toBeChecked()
  await expect(step).toBeFocused()
  await page.keyboard.press('Space')
  await expect(step).not.toBeChecked()
  await expect(step).toBeFocused()
  expect(writes).toEqual([[0, 1], [0]])
  const restart = button(page, 'Запустить защиту ещё раз')
  await restart.press('Enter')
  await expect(button(page, 'Отмена')).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(restart).toBeFocused()
})
