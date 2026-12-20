import { randomBytes } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { button, createGroup, expectOneBubble, field, invite, join, register } from './chat'
import { invitePair } from './invites'

const menu = (page: Page) => button(page, 'Меню сообщения')
const editor = (page: Page) => field(page, 'Текст сообщения')
const reaction = (page: Page) => page.getByLabel('👍 1', { exact: true })

function response(page: Page, method: string, path: string) {
  return page.waitForResponse(res =>
    res.request().method() === method && new URL(res.url()).pathname === path, { timeout: 10_000 })
}

async function edit(page: Page, draft: string) {
  await page.bringToFront()
  await menu(page).click()
  await button(page, 'Изменить').click()
  await editor(page).fill(draft)
}

test('Упоминание, реакции, конфликт правок и удаление модератором', async ({ browser, baseURL }) => {
  const [codeI, codeJ] = invitePair('I', 'J')
  const suffix = randomBytes(6).toString('hex')
  const ownerName = 'owner_' + suffix
  const authorName = 'author_' + suffix
  const options = { baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' as const }
  const desktop = await browser.newContext({ ...options, viewport: { width: 1440, height: 900 } })
  const mobile = await browser.newContext({ ...options, viewport: { width: 390, height: 844 } })
  try {
    const [owner, author] = await Promise.all([desktop.newPage(), mobile.newPage()])
    await Promise.all([
      register(owner, codeI, ownerName, 'Соня'),
      register(author, codeJ, authorName, 'Петя'),
    ])
    const title = 'Кинозал'
    const url = await createGroup(owner, title)
    await invite(owner, authorName)
    await join(author, url, title)
    await button(owner, 'Закрыть').click()

    // The emoji counts as one Unicode code point, even though it has two UTF-16 units.
    const prefix = '🎬 Привет '
    const original = prefix + '@' + ownerName + ' сеанс в пять'
    await field(author, 'Сообщение').fill(prefix + '@own')
    await button(author, 'Упомянуть @' + ownerName).click()
    await field(author, 'Сообщение').fill(original)
    const [posted] = await Promise.all([
      response(author, 'POST', '/v1' + new URL(url).pathname + '/messages'),
      button(author, 'Отправить').click(),
    ])
    expect(posted.status()).toBe(201)
    const sent = await posted.json()
    const start = [...prefix].length
    expect(sent.mentions).toEqual([{ account_id: expect.any(String), start, end: start + 1 + ownerName.length }])
    const path = '/v1/messages/' + sent.message_id
    await expectOneBubble(owner, 'Петя', original)
    const other = await mobile.newPage()
    await other.goto(url)
    await expectOneBubble(other, 'Вы', original)
    const first = 'Начало сеанса в шесть'
    const second = 'Приходим за полчаса'
    await edit(other, second)
    await edit(author, first)

    // Both editors hold version 1. A reaction must not invalidate either draft.
    await menu(owner).click()
    await expect(button(owner, 'Изменить')).toHaveCount(0)
    await button(owner, 'Поставить реакцию 👍').click()
    await expect(reaction(owner)).toBeVisible()
    const [saved] = await Promise.all([
      response(author, 'PATCH', path),
      button(author, 'Сохранить').click(),
    ])
    expect(saved.status()).toBe(200)
    expect(await saved.json()).toMatchObject({
      created_seq: sent.created_seq, content_version: 2, text: first,
      reactions: [{ emoji_id: 'like', count: 1, mine: false }],
    })
    await expectOneBubble(owner, 'Петя', first)
    await expect(reaction(author)).toBeVisible()
    await other.bringToFront()
    const [conflict] = await Promise.all([
      response(other, 'PATCH', path),
      button(other, 'Сохранить').click(),
    ])
    expect(conflict.status()).toBe(409)
    await expect(other.getByText('Сообщение изменено на другом устройстве', { exact: true })).toBeVisible()
    await expect(editor(other)).toHaveValue(second)
    await button(other, 'Сохранить мою версию').click()
    await expectOneBubble(owner, 'Петя', second)
    await menu(owner).click()
    await button(owner, 'Снять реакцию 👍').click()
    await expect(reaction(other)).toHaveCount(0)
    await author.bringToFront()
    await expectOneBubble(author, 'Вы', second)
    await expect(reaction(author)).toHaveCount(0)

    // Hold a real PATCH until the moderator's deletion has committed.
    const lateText = 'Запоздалая правка'
    await edit(author, lateText)
    await menu(owner).click()
    await button(owner, 'Удалить для всех').click()
    const removed = response(owner, 'DELETE', path)
    await author.route(url => url.pathname === path, async route => {
      await removed
      await route.continue()
    }, { times: 1 })
    const late = response(author, 'PATCH', path)
    await Promise.all([
      author.waitForRequest(req => req.method() === 'PATCH' && new URL(req.url()).pathname === path),
      button(author, 'Сохранить').click(),
    ])
    await button(owner, 'Удалить').click()
    expect((await removed).status()).toBe(200)
    const rejected = await late
    expect(rejected.status()).toBe(409)
    expect(await rejected.json()).toMatchObject({ code: 'message_deleted' })
    await other.bringToFront()
    // The compact layout keeps the sidebar preview mounted for browser Back.
    const tombstone = (page: Page) => page.getByTestId('message-history').getByText('Сообщение удалено', { exact: true })
    await expect(tombstone(other)).toBeVisible()
    await expect(menu(other)).toHaveCount(0)
    await author.reload()
    await expect(tombstone(author)).toBeVisible()
    for (const page of [author, other, owner]) {
      await expect(page.getByText(second, { exact: false })).toHaveCount(0)
      await expect(page.getByText(lateText, { exact: false })).toHaveCount(0)
    }
  } finally {
    await Promise.all([mobile.close(), desktop.close()])
  }
})
