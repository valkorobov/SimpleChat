import { randomBytes } from 'node:crypto'
import { expect, type Page } from '@playwright/test'

export const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
export const field = (page: Page, label: string) => page.getByLabel(label, { exact: true })

export async function chooseAttachment(page: Page) {
  const chooser = page.waitForEvent('filechooser', { timeout: 10_000 })
  await button(page, 'Прикрепить файл').click()
  const files = button(page, 'Файлы')
  const menu = await Promise.race([chooser.then(() => false), files.waitFor().then(() => true)])
  if (menu) await files.click()
  return chooser
}

export async function register(page: Page, code: string, username: string, displayName: string,
  password = randomBytes(24).toString('base64url')) {
  await page.goto('/')
  await button(page, 'У меня есть приглашение').click()
  await field(page, 'Логин').fill('login_' + username)
  await field(page, 'Публичное имя').fill(username)
  await field(page, 'Отображаемое имя').fill(displayName)
  // Playwright's default fill error includes the input value. Keep secrets out of diagnostics.
  try {
    await field(page, 'Код приглашения').fill(code)
    await field(page, 'Пароль').fill(password)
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
  const bubble = page.getByTestId('message-history').getByLabel(new RegExp(`^${author}, ${text}, `))
  await expect(bubble).toHaveCount(1)
  await expect(bubble).toBeVisible()
  if (author === 'Вы') await expect(bubble).toHaveAttribute('aria-label',
    /, (Отправлено|Прочитано( хотя бы одним участником)?)$/)
}

export async function find(page: Page, name: string) {
  await field(page, 'Поиск по имени').fill('@' + name)
  await button(page, 'Найти').click()
}

export async function invite(page: Page, name: string) {
  await button(page, 'Сведения о чате').click()
  // The centered sheet moves when the member list arrives.
  await expect(page.getByRole('heading', { name: /^\d+ участник(а|ов)?$/ })).toBeVisible()
  await button(page, 'Пригласить участника').click()
  await find(page, name)
  await button(page, 'Пригласить').click()
  await expect(button(page, 'Отозвать приглашение')).toBeVisible()
}

export async function join(page: Page, url: string, group: string) {
  await page.bringToFront()
  await button(page, 'Приглашения в группы').click()
  await expect(page.getByText(group, { exact: true })).toBeVisible()
  const [snapshot] = await Promise.all([
    page.waitForResponse(res => new URL(res.url()).pathname === '/v1' + new URL(url).pathname + '/messages'
      && res.request().method() === 'GET', { timeout: 10_000 }),
    button(page, 'Вступить').click(),
  ])
  expect(snapshot.status()).toBe(200)
  await expect(page).toHaveURL(url)
  const { membership_id } = await snapshot.json()
  expect(membership_id).toEqual(expect.any(String))
  return membership_id as string
}

export async function createGroup(owner: Page, group: string) {
  await button(owner, 'Новый чат').click()
  await button(owner, 'Создать группу').click()
  await field(owner, 'Название группы').fill(group)
  await button(owner, 'Создать').click()
  await expect(owner).toHaveURL(/\/chats\/[0-9a-f-]{36}$/)
  return owner.url()
}
