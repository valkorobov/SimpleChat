import { randomBytes } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { button, expectOneBubble, field, register } from './chat'

const group = 'Книжный клуб'
const inbox = (page: Page) => button(page, 'Приглашения в группы')
const info = (page: Page) => button(page, 'Сведения о чате')

async function send(page: Page, text: string) {
  await field(page, 'Сообщение').fill(text)
  await button(page, 'Отправить').click()
  await expectOneBubble(page, 'Вы', text)
}

async function find(page: Page, name: string) {
  await field(page, 'Поиск по имени').fill('@' + name)
  await button(page, 'Найти').click()
}

async function invite(page: Page, name: string) {
  await info(page).click()
  await button(page, 'Пригласить участника').click()
  await find(page, name)
  await button(page, 'Пригласить').click()
  await expect(button(page, 'Отозвать приглашение')).toBeVisible()
}

async function join(page: Page, url: string) {
  await page.bringToFront()
  await inbox(page).click()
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

test('Группа, согласие на вступление, отзыв доступа и повторное вступление', async ({
  browser, baseURL,
}) => {
  test.setTimeout(90_000)
  const suffix = randomBytes(6).toString('hex')
  const adminName = 'admin_' + suffix
  const memberName = 'reader_' + suffix
  const guestName = 'guest_' + suffix
  const options = { baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' as const }
  const contexts = await Promise.all([1440, 1440, 390, 390].map(width =>
    browser.newContext({ ...options, viewport: { width, height: 844 } })))
  try {
    const [owner, admin, member, guest] = await Promise.all(contexts.map(context => context.newPage()))
    const code = (key: string) => {
      const value = process.env['SIMPLECHAT_INVITE_' + key]
      if (!value) throw new Error('Задайте SIMPLECHAT_INVITE_' + key)
      return value
    }
    const [, , sessionId] = await Promise.all([
      register(owner, code('E'), 'owner_' + suffix, 'Наташа'),
      register(admin, code('F'), adminName, 'Саша'),
      register(member, code('G'), memberName, 'Антон'),
      register(guest, code('H'), guestName, 'Лена'),
    ])
    await button(owner, 'Новый чат').click()
    await button(owner, 'Создать группу').click()
    await field(owner, 'Название группы').fill(group)
    await button(owner, 'Создать').click()
    await expect(owner).toHaveURL(/\/chats\/[0-9a-f-]{36}$/)
    const groupURL = owner.url()
    const chat = '/v1' + new URL(groupURL).pathname
    const headers = { 'X-SimpleChat-Client': 'web', 'X-Session-Id': sessionId }
    const first = 'Встречаемся в субботу'
    const second = 'Беру с собой книгу'
    await send(owner, first)

    await invite(owner, adminName)
    await join(admin, groupURL)
    await expectOneBubble(admin, 'Наташа', first)
    await send(admin, second)
    await owner.bringToFront()
    await button(owner, 'Участник @' + adminName).click()
    await button(owner, 'Назначить администратором').click()
    await expect(button(owner, 'Участник @' + adminName)).toContainText('Администратор')
    await button(owner, 'Закрыть').click()
    await expectOneBubble(owner, 'Саша', second)

    // A personal invitation can be withdrawn while the recipient is looking at it.
    await invite(owner, guestName)
    await guest.bringToFront()
    await inbox(guest).click()
    await expect(button(guest, 'Вступить')).toBeVisible()
    await button(owner, 'Отозвать приглашение').click()
    await expect(guest.getByText('Нет активных приглашений', { exact: true })).toBeVisible()
    await expect(button(guest, 'Вступить')).toHaveCount(0)
    await button(owner, 'Закрыть').click()

    await admin.bringToFront()
    await invite(admin, memberName)
    await member.bringToFront()
    await expect(inbox(member)).toBeVisible()
    expect((await member.request.get(chat + '/messages', { headers })).status()).toBe(404)
    const original = await join(member, groupURL)
    await expectOneBubble(member, 'Наташа', first)
    await expectOneBubble(member, 'Саша', second)
    await expect(member.getByText('Новые сообщения', { exact: true })).toHaveCount(0)
    await field(member, 'Сообщение').fill('Старый черновик')

    await button(admin, 'Участник @' + memberName).click()
    await button(admin, 'Исключить из группы').click()
    await button(admin, 'Исключить').click()
    await expect(member).toHaveURL(/\/chats\/?$/)
    await expect(member.getByRole('alert')).toHaveText('У вас больше нет доступа к группе')
    await expect(member.getByText(group, { exact: true })).toHaveCount(0)
    await expect(field(member, 'Сообщение')).toHaveCount(0)
    await expect(member.getByText(first, { exact: true })).toHaveCount(0)
    const third = 'Поменяли время встречи'
    await send(owner, third)
    for (const path of ['/messages', '/events?after=0']) {
      expect((await member.request.get(chat + path, { headers })).status()).toBe(404)
    }
    await invite(owner, memberName)
    expect(await join(member, groupURL)).not.toBe(original)
    await expectOneBubble(member, 'Наташа', third)
    await expect(field(member, 'Сообщение')).toHaveValue('')
    await button(owner, 'Закрыть').click()
    await button(admin, 'Закрыть').click()

    // A block freezes the direct thread, but the same users can still talk in a group.
    await button(owner, 'Новый чат').click()
    await find(owner, memberName)
    await button(owner, 'Открыть чат').click()
    await expect(owner).not.toHaveURL(groupURL)
    await expect(button(owner, 'Антон')).toBeVisible()
    const direct = 'Это личная переписка'
    await send(owner, direct)
    await button(member, 'К чатам').click()
    await member.getByRole('button', { name: /^Наташа/ }).click()
    await expectOneBubble(member, 'Наташа', direct)
    await expect(field(member, 'Сообщение')).toBeVisible()
    await info(owner).click()
    await button(owner, 'Заблокировать').click()
    await button(owner, 'Заблокировать').click()
    await expect(field(member, 'Сообщение')).toHaveCount(0)
    await expectOneBubble(member, 'Наташа', direct)
    await button(member, 'К чатам').click()
    await member.getByRole('button', { name: /^Книжный клуб/ }).click()
    await send(member, 'До встречи в клубе')
    await admin.bringToFront()
    await expectOneBubble(admin, 'Антон', 'До встречи в клубе')
  } finally {
    await Promise.all(contexts.map(context => context.close()))
  }
})
