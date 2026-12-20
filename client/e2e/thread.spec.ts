import { randomBytes } from 'node:crypto'
import { expect, test, type Locator } from '@playwright/test'
import { button, createGroup, expectOneBubble, field, register } from './chat'
import { invitePair } from './invites'

function historyOffset(message: Locator) {
  return message.evaluate(node => {
    const history = node.closest('[data-testid="message-history"]')!
    return node.getBoundingClientRect().top - history.getBoundingClientRect().top
  })
}

async function expectPosition(message: Locator, y: number) {
  await expect(message).toBeInViewport()
  await expect.poll(async () => Math.abs(await historyOffset(message) - y)).toBeLessThanOrEqual(2)
  // Verify a late layout pass doesn't undo the initial placement.
  await message.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  expect(Math.abs(await historyOffset(message) - y)).toBeLessThanOrEqual(2)
}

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
  const y = await historyOffset(target)
  await input.fill(lines)
  await expectPosition(target, y)
  await button(page, 'Стикеры').click()
  await expect(page.getByRole('button', { name: /^Стикер / }).first()).toBeVisible()
  await expectPosition(target, y)
  await button(page, 'Стикеры').click()
  for (const width of [540, 320, 839, 840, 1440, 390]) {
    await page.setViewportSize({ width, height: 740 })
    await expectPosition(target, y)
    await expect(input).toHaveValue(lines)
    await expect(jump).toBeInViewport()
  }
  await page.goBack()
  await page.getByRole('button', { name: /^Съёмки,/ }).click()
  await expect(input).toHaveValue(lines)
  await expectPosition(target, y)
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

test('Возврат к сообщению за пределами первой порции отрисованных строк', async ({ page }) => {
  test.setTimeout(120_000)
  const [invite] = invitePair('AO', 'AP')
  await page.setViewportSize({ width: 390, height: 744 })
  await register(page, invite, 'long_' + randomBytes(6).toString('hex'), 'Фотограф')
  const url = await createGroup(page, 'Архив прогулки')
  const input = field(page, 'Сообщение')
  const feed = page.getByTestId('message-history')
  const captions = ['Пустая улица.', 'Камни на берегу, парусник на горизонте.',
    'Встречаемся возле моста, серебристый свет уже на деревьях.']
  const text = (n: number) => `Кадр №${n}. ${captions[n % captions.length]}`
  // Keep the full history cached. A reload would replace it with a single
  // server page, so even the last message would be in the first render batch.
  for (let n = 1; n <= 205; n++) {
    await input.fill(text(n))
    await input.press('Enter')
    await expectOneBubble(page, 'Вы', text(n))
  }
  const last = feed.getByText(text(205), { exact: true })
  const target = feed.getByText(text(185), { exact: true })
  const jump = button(page, 'К последнему сообщению')
  await expect(last).toBeInViewport()
  await target.evaluate(node => node.scrollIntoView({ block: 'start' }))
  await expect(jump).toBeVisible()
  await input.fill('Не отправлено')
  const y = await historyOffset(target)
  for (let pass = 0; pass < 3; pass++) {
    await page.goBack()
    await page.getByRole('button', { name: /^Архив прогулки,/ }).click()
    await expect(page).toHaveURL(url)
    await expect(input).toHaveValue('Не отправлено')
    await expectPosition(target, y)
  }
  await jump.click()
  await expect(last).toBeInViewport()
})
