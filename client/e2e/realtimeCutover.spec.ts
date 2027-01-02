import { randomBytes } from 'node:crypto'
import { existsSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { expect, test, type Page } from '@playwright/test'
import { button, expectOneBubble, field, find, register } from './chat'
import { invitePair } from './invites'

const folder = process.env.SIMPLECHAT_E2E_REALTIME_DIR
test.skip(!folder, 'Run via ops/load/realtime_browser.py on a disposable project')

function observe(page: Page) {
  const count = { ready: 0, closed: 0, tickets: 0, hints: 0 }
  page.on('response', r => {
    if (r.status() === 200 && new URL(r.url()).pathname === '/v1/sessions/ws-tickets') count.tickets++
  })
  page.on('websocket', ws => {
    if (new URL(ws.url()).pathname !== '/v1/events') return
    let acknowledged = false
    ws.on('framereceived', ({ payload }) => {
      const frame = JSON.parse(payload.toString())
      if (frame.v === 1 && frame.type === 'ready' && frame.presence === true && frame.typing === true) {
        count.ready++
        acknowledged = true
      }
      if (acknowledged && frame.type === 'chat.changed') count.hints++
    })
    ws.on('close', () => { if (acknowledged) count.closed++ })
  })
  return count
}

// Synchronize with Compose without intercepting requests or mocking the socket.
async function stage(op: 'stop' | 'start', index: number) {
  const marker = join(folder!, op + '-' + index)
  writeFileSync(marker, '')
  await expect.poll(() => existsSync(marker + '.done'), { timeout: 120_000 }).toBe(true)
}

async function send(page: Page, text: string, saved = false) {
  await page.bringToFront()
  const draft = field(page, 'Сообщение')
  if (!saved) await draft.fill(text)
  await expect(draft).toHaveValue(text)
  const [res] = await Promise.all([
    page.waitForResponse(r => r.request().method() === 'POST' && new URL(r.url()).pathname.endsWith('/messages')),
    button(page, 'Отправить').click(),
  ])
  expect(res.status()).toBe(201)
  await expectOneBubble(page, 'Вы', text)
}

test('Восстановление диалога при перезапуске Realtime', async ({ browser, baseURL }) => {
  test.setTimeout(480_000)
  const [a, b] = invitePair('A', 'B')
  const suffix = randomBytes(6).toString('hex')
  const options = { baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' as const }
  const alice = await browser.newPage(options)
  const bob = await browser.newPage(options)
  const sender = observe(alice)
  const recipient = observe(bob)
  try {
    await Promise.all([
      register(alice, a, 'alice_' + suffix, 'Алиса'),
      register(bob, b, 'boris_' + suffix, 'Борис'),
    ])
    await expect.poll(() => sender.ready > 0 && recipient.ready > 0).toBe(true)
    await button(alice, 'Новый чат').click()
    await find(alice, 'boris_' + suffix)
    await button(alice, 'Открыть чат').click()
    await expect(alice).toHaveURL(/\/chats\/[0-9a-f-]{36}$/)
    const chat = alice.url()
    const first = 'Первая доставка'
    await send(alice, first)
    await expect.poll(() => recipient.hints).toBeGreaterThan(0)
    await bob.getByTestId('chat-row-' + new URL(chat).pathname.split('/').pop()).click()
    await expectOneBubble(bob, 'Алиса', first)
    await expect(bob).toHaveURL(chat)
    await expect(alice.getByTestId('thread-subtitle')).toHaveText('Онлайн')
    const messages = [{ from: alice, text: first }]
    for (let i = 0; i < 4; i++) {
      const draft = 'Ответ номер ' + (i + 1)
      const missed = 'Во время перезапуска ' + (i + 1)
      const before = [{ ...sender }, { ...recipient }]
      await bob.bringToFront()
      await field(bob, 'Сообщение').fill(draft)
      await expect(alice.getByTestId('thread-subtitle')).toHaveText('Печатает…')
      await stage('stop', i)
      await expect.poll(() => sender.closed > before[0].closed && recipient.closed > before[1].closed).toBe(true)
      await send(alice, missed)
      expect(sender.ready).toBe(before[0].ready)
      expect(recipient.ready).toBe(before[1].ready)
      messages.push({ from: alice, text: missed })
      await stage('start', i)
      await expect.poll(() => sender.ready > before[0].ready && recipient.ready > before[1].ready,
        { timeout: 60_000 }).toBe(true)
      expect(sender.tickets).toBeGreaterThan(before[0].tickets)
      expect(recipient.tickets).toBeGreaterThan(before[1].tickets)
      await expect(alice).toHaveURL(chat)
      await expect(bob).toHaveURL(chat)
      await expectOneBubble(bob, 'Алиса', missed)
      const hints = sender.hints
      await send(bob, draft, true)
      await expect.poll(() => sender.hints).toBeGreaterThan(hints)
      await expectOneBubble(alice, 'Борис', draft)
      messages.push({ from: bob, text: draft })
      for (const page of [alice, bob]) await expect(page.getByTestId('thread-subtitle')).toHaveText('Онлайн')
    }
    for (const { from, text } of messages) {
      await expectOneBubble(alice, from === alice ? 'Вы' : 'Борис', text)
      await expectOneBubble(bob, from === bob ? 'Вы' : 'Алиса', text)
    }
    console.log('Both clients show all messages once', messages.length, sender, recipient)
  } finally {
    await alice.close()
    await bob.close()
  }
})
