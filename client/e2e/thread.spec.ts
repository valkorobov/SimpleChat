import { randomBytes } from 'node:crypto'
import { expect, test } from '@playwright/test'
import { button, createGroup, expectOneBubble, field, register } from './chat'
import { invitePair } from './invites'

test('Позиция в истории, рост черновика и ручной повтор после отключения сети', async ({ page }) => {
  const [invite] = invitePair('AC', 'AD')
  await page.setViewportSize({ width: 390, height: 740 })
  await register(page, invite, 'history_' + randomBytes(6).toString('hex'), 'Вера')
  const url = await createGroup(page, 'Съёмки')
  const endpoint = '/v1' + new URL(url).pathname + '/messages'
  const input = field(page, 'Сообщение')
  const feed = page.getByTestId('message-history')
  const send = button(page, 'Отправить')
  const sizes = () => input.evaluate(node => ({ height: node.clientHeight, content: node.scrollHeight }))
  const single = (await sizes()).height
  const lines = 'А\nБ\nВ\nГ\nД\nЕ'
  await input.fill(lines)
  await expect.poll(async () => (await sizes()).height).toBeGreaterThan(single + 90)
  const six = (await sizes()).height
  await input.press('Shift+Enter')
  await page.keyboard.insertText('Ж')
  await expect(input).toHaveValue(lines + '\nЖ')
  expect((await sizes()).height).toBe(six)
  expect((await sizes()).content).toBeGreaterThan(six)
  await input.fill('')
  await expect.poll(async () => (await sizes()).height).toBe(single)

  // Each message wraps differently as the window changes width.
  const key = (n: number) => 'Кадр ' + n + '. ' + 'Свет на набережной уже изменился, дождёмся заката. '.repeat(3).trim()
  const target = feed.getByText(key(5), { exact: true })
  const jump = button(page, 'К последнему сообщению')
  for (let n = 1; n <= 14; n++) {
    await input.fill(key(n))
    await input.press('Enter')
    await expectOneBubble(page, 'Вы', key(n))
    if (n < 12) continue
    // Scroll as soon as the receipt appears. A late layout callback must not undo the scroll.
    await expect(feed.getByText(key(n), { exact: true })).toBeInViewport()
    await target.evaluate(node => node.scrollIntoView({ block: 'start' }))
    await expect(jump).toBeVisible()
    if (n < 14) {
      await jump.click()
      await expect(jump).toHaveCount(0)
    }
  }
  const offset = () => target.evaluate(node => {
    const history = node.closest('[data-testid="message-history"]')!
    return node.getBoundingClientRect().top - history.getBoundingClientRect().top
  })
  const y = await offset()
  const samePosition = async () => {
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    await expect.poll(async () => Math.abs(await offset() - y)).toBeLessThanOrEqual(2)
  }
  await input.fill(lines)
  await samePosition()
  await button(page, 'Стикеры').click()
  await expect(page.getByRole('button', { name: /^Стикер / }).first()).toBeVisible()
  await samePosition()
  await button(page, 'Стикеры').click()
  for (const width of [540, 320, 839, 840, 1440, 390]) {
    await page.setViewportSize({ width, height: 740 })
    await samePosition()
    await expect(input).toHaveValue(lines)
    await expect(jump).toBeInViewport()
  }
  await page.goBack()
  await page.getByRole('button', { name: /^Съёмки,/ }).click()
  await expect(input).toHaveValue(lines)
  await samePosition()
  await jump.click()
  await expect(feed.getByText(key(14), { exact: true })).toBeInViewport()

  const offline = 'На сегодня всё'
  const attempts: string[] = []
  page.on('request', request => {
    if (new URL(request.url()).pathname === endpoint && request.method() === 'POST') {
      attempts.push(request.postDataJSON().client_message_id)
    }
  })
  await input.fill(offline)
  await page.context().setOffline(true)
  await send.click()
  await expect(feed.getByText('Не отправлено', { exact: true })).toBeVisible()
  const retry = button(page, 'Повторить')
  await expect(retry).toBeInViewport()
  await page.context().setOffline(false)
  await expect(retry).toBeVisible()
  expect(attempts).toEqual([])
  await retry.click()
  await expectOneBubble(page, 'Вы', offline)
  await expect(retry).toHaveCount(0)
  expect(attempts).toEqual([expect.any(String)])
})
