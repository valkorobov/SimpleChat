import { randomBytes } from 'node:crypto'
import { expect, type Page } from '@playwright/test'

export const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
export const field = (page: Page, label: string) => page.getByLabel(label, { exact: true })

export async function register(page: Page, code: string, username: string, displayName: string) {
  await page.goto('/')
  await button(page, 'У меня есть приглашение').click()
  await field(page, 'Логин').fill('login_' + username)
  await field(page, 'Публичное имя').fill(username)
  await field(page, 'Отображаемое имя').fill(displayName)
  // Playwright's default fill error includes the input value. Keep secrets out of diagnostics.
  try {
    await field(page, 'Код приглашения').fill(code)
    await field(page, 'Пароль').fill(randomBytes(24).toString('base64url'))
  } catch {
    throw new Error('Не удалось заполнить код приглашения или пароль')
  }
  const [response] = await Promise.all([
    page.waitForResponse(res => new URL(res.url()).pathname === '/v1/registrations'
      && res.request().method() === 'POST', { timeout: 10_000 }),
    button(page, 'Создать аккаунт').click(),
  ])
  expect(response.status()).toBe(201)
  await expect(button(page, 'Новый чат')).toBeVisible()
  return (await response.json()).session_id as string
}

export async function expectOneBubble(page: Page, author: string, text: string) {
  // Desktop also displays a preview in the sidebar. Count the accessible feed entries only.
  const bubble = page.getByLabel(new RegExp(`^${author}, ${text}, `))
  await expect(bubble).toHaveCount(1)
  await expect(bubble).toBeVisible()
  if (author === 'Вы') await expect(bubble).toHaveAttribute('aria-label', /, Отправлено$/)
}
