import { expect, test } from '@playwright/test'
import { button, field } from './chat'

test('Web использует адрес страницы для сессии и входа без ручного выбора сервера', async ({ page }) => {
  const requests: string[] = []
  await page.route('**/v1/**', async route => {
    const url = new URL(route.request().url())
    requests.push(url.href)
    const code = url.pathname === '/v1/sessions' ? 'invalid_credentials' : 'invalid_session'
    await route.fulfill({ status: 401, json: { code } })
  })
  await page.goto('/?server=https://other.invalid')
  await expect(field(page, 'Логин')).toBeVisible()
  await expect(button(page, 'Сервер')).toHaveCount(0)
  await expect(field(page, 'Адрес сервера')).toHaveCount(0)
  await field(page, 'Логин').fill('ExampleUser')
  await field(page, 'Пароль').fill('example-password')
  await button(page, 'Войти').click()
  await expect(page.getByText('Проверьте логин и пароль.')).toBeVisible()
  const origin = new URL(page.url()).origin
  expect(requests).toEqual(['/sessions/current', '/sessions/refresh', '/sessions'].map(path => origin + '/v1' + path))
})
