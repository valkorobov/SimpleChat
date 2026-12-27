import { randomBytes, randomUUID } from 'node:crypto'
import { expect, test } from '@playwright/test'
import { button, field, find, register } from './chat'
import { prepareFixture } from './fixture'
import { invitePair } from './invites'

test('Независимые источники, смена чата, восстановление текста и подпись', async ({ page }) => {
  await prepareFixture(page)
  const sent: boolean[] = []
  let signal: (source: string, active: boolean) => void
  await page.routeWebSocket('**/v1/events*', socket => {
    socket.onMessage(data => {
      const frame = JSON.parse(data.toString())
      if (frame.ticket) socket.send(JSON.stringify({ v: 1, type: 'ready', typing: true }))
      if (frame.type === 'typing') sent.push(frame.active)
    })
    signal = (source, active) => socket.send(JSON.stringify({
      v: 1, type: 'typing', chat_id: page.url().split('/').pop(), source, active,
    }))
  })
  await field(page, 'Логин').fill('usermobile')
  await field(page, 'Пароль').fill('local-qa-test-only')
  await button(page, 'Войти').click()
  const row = page.getByRole('button', { name: /^Максим Лебедев,/ })
  await row.click()
  const title = page.getByTestId('thread-subtitle')
  const draft = field(page, 'Сообщение')
  await draft.focus()
  await expect(title).toHaveText('@friend2')
  const first = randomUUID()
  const second = randomUUID()
  signal!(first, true)
  await expect(title).toHaveText('Печатает…')
  signal!(second, true)
  signal!(first, false)
  await page.keyboard.insertText('Вставка')
  await expect.poll(() => sent).toEqual([true])
  await expect(title).toHaveText('Печатает…')
  signal!(second, false)
  await expect(title).toHaveText('@friend2')
  await page.getByRole('button', { name: /^Кира Орлова,/ }).click()
  await expect.poll(() => sent).toEqual([true, false])
  await row.click()
  await expect(draft).toHaveValue('Вставка')
  await draft.focus()
  await page.route('**/v1/uploads', route => route.fulfill({ status: 413, json: { code: 'too_large' } }))
  const dataTransfer = await page.evaluateHandle(() => {
    const data = new DataTransfer()
    data.items.add(new File(['test'], 'пример.txt', { type: 'text/plain' }))
    return data
  })
  await draft.dispatchEvent('dragover', { dataTransfer })
  await draft.dispatchEvent('drop', { dataTransfer })
  const caption = field(page, 'Подпись')
  await expect(caption).toHaveValue('Вставка')
  expect(sent).toEqual([true, false])
  await caption.fill('Подпись к фото')
  await expect.poll(() => sent).toEqual([true, false, true])
  await caption.fill('   ')
  await expect.poll(() => sent).toEqual([true, false, true, false])
})

test('Набор виден только собеседнику, исчезает при паузе, очистке и отправке', async ({
  page: alice, browser, baseURL,
}) => {
  test.skip(process.env.SIMPLECHAT_E2E_TYPING !== '1', 'Requires SIMPLECHAT_TYPING=1 in Realtime')
  const [a, b] = invitePair('A', 'B')
  const suffix = randomBytes(6).toString('hex')
  const peer = 'boris_' + suffix
  const bob = await browser.newPage({ baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block',
    viewport: { width: 375, height: 750 } })
  const frames: boolean[] = []
  alice.on('websocket', socket => {
    socket.on('framesent', ({ payload }) => {
      const frame = JSON.parse(payload.toString())
      if (frame.type === 'typing') frames.push(frame.active)
    })
  })
  try {
    await Promise.all([register(alice, a, 'alisa_' + suffix, 'Алиса'), register(bob, b, peer, 'Борис')])
    await button(alice, 'Новый чат').click()
    await find(alice, peer)
    await button(alice, 'Открыть чат').click()
    const draft = field(alice, 'Сообщение')
    const title = bob.getByTestId('thread-subtitle')
    await draft.fill('Привет')
    await button(alice, 'Отправить').click()
    await expect(alice.getByTestId('thread-subtitle')).toHaveText('Онлайн')
    expect(frames).toEqual([])
    await bob.getByTestId('chat-row-' + alice.url().split('/').pop()).click()
    await expect(title).toHaveText('Онлайн')
    // Wait for the read receipt and the chat refresh it causes before counting HTTP reads.
    await expect(alice.getByTestId('message-history').getByTitle('Прочитано')).toBeVisible()
    await alice.bringToFront()
    await draft.fill('Секретный черновик')
    await expect(title).toHaveText('Печатает…')
    await expect(button(bob, 'Алиса')).toHaveAccessibleDescription('Печатает…')
    await expect(alice.getByTestId('thread-subtitle')).toHaveText('Онлайн')
    await draft.fill('')
    await expect(title).toHaveText('Онлайн')
    const reads: string[] = []
    bob.on('request', request => {
      if (/\/(presence|chats|messages|events)$/.test(new URL(request.url()).pathname)) reads.push(new URL(request.url()).pathname.split('/').pop()!)
    })
    await draft.fill('Текст')
    await expect(title).toHaveText('Печатает…')
    await expect(title).toHaveText('Онлайн', { timeout: 5000 })
    expect(reads).toEqual([])
    expect(frames).toEqual([true, false, true, false])
    const menu = alice.getByTestId('message-history').getByRole('button', { name: 'Меню сообщения' })
    await menu.first().click()
    await button(alice, 'Ответить').click()
    await expect(alice.getByTestId('reply-preview')).toBeVisible()
    expect(frames).toEqual([true, false, true, false])
    await draft.fill('Ответ')
    await expect(title).toHaveText('Печатает…')
    await draft.press('Enter')
    await expect(title).toHaveText('Онлайн')
    await expect(bob.getByTestId('message-history').getByText('Ответ', { exact: true })).toBeVisible()
    await menu.last().click()
    await button(alice, 'Изменить').click()
    await field(alice, 'Текст сообщения').fill('Правка')
    await alice.keyboard.press('Escape')
    await expect(field(alice, 'Текст сообщения')).toHaveCount(0)
    expect(frames).toEqual([true, false, true, false, true, false])

    await bob.bringToFront()
    await field(bob, 'Сообщение').fill('Набираю')
    await expect(alice.getByTestId('thread-subtitle')).toHaveText('Печатает…')
    await field(bob, 'Сообщение').blur()
    await expect(alice.getByTestId('thread-subtitle')).toHaveText('Онлайн')

    const tab = await alice.context().newPage()
    await tab.goto(alice.url())
    await expect(tab.getByTestId('thread-subtitle')).toHaveText('Онлайн')
    await field(tab, 'Сообщение').fill('Вторая вкладка')
    await expect(title).toHaveText('Печатает…')
    await tab.evaluate(() => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' })
      Object.defineProperty(document, 'hidden', { configurable: true, value: true })
      document.dispatchEvent(new Event('visibilitychange'))
    })
    await expect(title).toHaveText('Онлайн', { timeout: 2500 })
    await tab.close()
  } finally { await bob.close() }
})
