import { randomBytes } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { button, createGroup, expectOneBubble, field, find, invite, join, register } from './chat'
import { invitePair } from './invites'

const group = 'Книжный клуб'
const inbox = (page: Page) => button(page, 'Приглашения в группы')
const info = (page: Page) => button(page, 'Сведения о чате')

async function send(page: Page, text: string) {
  await field(page, 'Сообщение').fill(text)
  await button(page, 'Отправить').click()
  await expectOneBubble(page, 'Вы', text)
}

test('Передача владения, выход и закрытие группы требуют отдельных подтверждений', async ({
  page: owner, browser, baseURL,
}) => {
  const [a, b] = invitePair('AG', 'AH')
  const suffix = randomBytes(6).toString('hex')
  const first = 'owner_' + suffix
  const second = 'next_' + suffix
  const next = await browser.newPage({ baseURL, serviceWorkers: 'block', ignoreHTTPSErrors: true,
    viewport: { width: 390, height: 844 } })
  try {
    await Promise.all([register(owner, a, first, 'Катя'), register(next, b, second, 'Лена')])
    const url = await createGroup(owner, group)
    await invite(owner, second)
    await join(next, url, group)
    await info(next).click()
    await expect(button(next, 'Покинуть группу')).toBeVisible()
    await expect(button(next, 'Пригласить участника')).toHaveCount(0)
    await expect(button(next, 'Участник @' + first)).toHaveCount(0)
    await owner.bringToFront()
    const person = button(owner, 'Участник @' + second)
    await expect(person).toBeVisible()
    await expect(button(owner, 'Закрыть группу')).toHaveCount(0)
    await expect(button(owner, 'Покинуть группу')).toHaveCount(0)
    await person.click()
    const transfer = button(owner, 'Передать владение')
    await transfer.click()
    await expect(owner.getByText('Передать группу @' + second + '? Вы останетесь администратором.')).toBeVisible()
    await button(owner, 'Отмена').click()
    await expect(button(owner, 'Назначить администратором')).toBeVisible()
    await transfer.click()
    await transfer.click()
    const leave = button(owner, 'Покинуть группу')
    await expect(leave).toBeVisible()
    await expect(person).toHaveCount(0)
    await expect(button(owner, 'Пригласить участника')).toBeVisible()
    await expect(button(next, 'Участник @' + first)).toContainText('Администратор')
    await leave.click()
    await expect(owner.getByText(/Вы потеряете доступ к переписке и файлам/)).toBeVisible()
    await button(owner, 'Отмена').click()
    await expect(owner).toHaveURL(url)
    await leave.click()
    await leave.click()
    await expect(owner).toHaveURL(/\/chats\/?$/)
    await expect(owner.getByText('У вас больше нет доступа к группе')).toHaveCount(0)
    await next.bringToFront()
    const close = button(next, 'Закрыть группу')
    await close.click()
    await expect(next.getByText(/История группы станет недоступна/)).toBeVisible()
    await button(next, 'Отмена').click()
    await expect(next).toHaveURL(url)
    await close.click()
    await close.click()
    await expect(next).toHaveURL(/\/chats\/?$/)
    await expect(next.getByText(group, { exact: true })).toHaveCount(0)
    await expect(next.getByText('У вас больше нет доступа к группе')).toHaveCount(0)
  } finally { await next.close() }
})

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
    const [codeE, codeF] = invitePair('E', 'F')
    const [codeG, codeH] = invitePair('G', 'H')
    const [, , sessionId] = await Promise.all([
      register(owner, codeE, 'owner_' + suffix, 'Наташа'),
      register(admin, codeF, adminName, 'Саша'),
      register(member, codeG, memberName, 'Антон'),
      register(guest, codeH, guestName, 'Лена'),
    ])
    const groupURL = await createGroup(owner, group)
    const chat = '/v1' + new URL(groupURL).pathname
    const headers = { 'X-SimpleChat-Client': 'web', 'X-Session-Id': sessionId }
    const first = 'Встречаемся в субботу'
    const second = 'Беру с собой книгу'
    await send(owner, first)

    await invite(owner, adminName)
    await join(admin, groupURL, group)
    await expectOneBubble(admin, 'Наташа', first)
    await send(admin, second)
    await owner.bringToFront()
    await button(owner, 'Участник @' + adminName).click()
    await button(owner, 'Назначить администратором').click()
    await expect(button(owner, 'Участник @' + adminName)).toContainText('Администратор')
    await button(owner, 'Закрыть').click()
    await expectOneBubble(owner, 'Саша', second)
    // Joining starts with no unread badge. It must not publish the older history as read.
    const old = owner.getByTestId('message-history').getByLabel(/^Вы, Встречаемся в субботу,/)
    await expect(old).toHaveAttribute('aria-label', /, Отправлено$/)
    const response = admin.getByTestId('message-history').getByLabel(/^Вы, Беру с собой книгу,/)
    await expect(response).toHaveAttribute('aria-label', /, Прочитано хотя бы одним участником$/)
    await expect(admin.getByTestId('chat-row-' + chat.split('/').pop()))
      .toHaveAccessibleName(/Беру с собой книгу, Прочитано хотя бы одним участником$/)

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
    const original = await join(member, groupURL, group)
    await expectOneBubble(member, 'Наташа', first)
    await expectOneBubble(member, 'Саша', second)
    await expect(member.getByText('Новые сообщения', { exact: true })).toHaveCount(0)
    await field(member, 'Сообщение').fill('Старый черновик')
    const list = await contexts[2].newPage()
    await list.goto('/chats')
    const row = list.getByTestId('chat-row-' + chat.split('/').pop())
    await row.click({ button: 'right' })
    await expect(button(list, 'Закрепить')).toBeVisible()

    await button(admin, 'Участник @' + memberName).click()
    await button(admin, 'Исключить из группы').click()
    await button(admin, 'Исключить').click()
    await expect(row).toHaveCount(0)
    await expect(button(list, 'Закрепить')).toHaveCount(0)
    await expect(button(list, 'Закрыть')).toHaveCount(0)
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
    expect(await join(member, groupURL, group)).not.toBe(original)
    await expect(row).toBeVisible()
    await expect(button(list, 'Закрепить')).toHaveCount(0)
    await list.close()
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
    // Only the admin has read the message. The owner is still in the direct chat.
    const sent = member.getByTestId('message-history').getByLabel(/^Вы, До встречи в клубе,/)
    await expect(sent).toHaveAttribute('aria-label', /, Прочитано хотя бы одним участником$/)
    await expect(sent.getByTitle('Прочитано хотя бы одним участником')).toBeVisible()
    await expect(owner.getByTestId('chat-row-' + chat.split('/').pop()))
      .toHaveAccessibleName(/Непрочитанных: 1, .*До встречи в клубе$/)
  } finally {
    await Promise.all(contexts.map(context => context.close()))
  }
})
