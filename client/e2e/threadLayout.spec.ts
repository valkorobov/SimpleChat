import { expect, test, type Page } from '@playwright/test'
import { button, field } from './chat'
import { openFixture } from './fixture'

const portrait = { width: 320, height: 568 }
const landscape = { width: 568, height: 320 }
test.use({ viewport: portrait, hasTouch: true })

async function openGroup(page: Page) {
  await openFixture(page)
  await page.getByRole('button', { name: /^Выходные в горах,/ }).tap()
  await expect(page.getByRole('button', { name: /^Перейти к сообщению,/ }).last()).toBeVisible()
  return field(page, 'Сообщение')
}

test('После поворота видна строка с курсором в конце и в середине ответа', async ({ page }) => {
  const input = await openGroup(page)
  await button(page, 'Меню сообщения').last().tap()
  await button(page, 'Ответить').tap()
  const lines = Array.from({ length: 10 }, (_, index) => 'Строка ' + (index + 1))
  const text = lines.join('\n')
  await input.fill(text)
  // The label and input share the same 154 px (six lines) or 88 px (three lines).
  const editor = input.locator('..')
  await expect(editor).toHaveCSS('height', '154px')
  for (const line of [10, 8]) {
    const position = lines.slice(0, line).join('\n').length
    await input.evaluate((element: HTMLTextAreaElement, offset) => {
      element.setSelectionRange(offset, offset)
      element.scrollTop = element.scrollHeight
    }, position)
    await page.setViewportSize(landscape)
    await expect(editor).toHaveCSS('height', '88px')
    await expect.poll(() => input.evaluate((element: HTMLTextAreaElement, line) => {
      const style = getComputedStyle(element)
      const height = parseFloat(style.lineHeight)
      const top = parseFloat(style.paddingTop) + (line - 1) * height - element.scrollTop
      return [element.selectionStart, element.selectionEnd, top >= 0 && top + height <= element.clientHeight]
    }, line)).toEqual([position, position, true])
    await expect(input).toBeFocused()
    await expect(input).toHaveValue(text)
    await page.setViewportSize(portrait)
    await expect(editor).toHaveCSS('height', '154px')
  }
})

test('При выборе упоминания остаются видны оригинал и кнопка возврата к ответу', async ({ page }) => {
  const input = await openGroup(page)
  await page.setViewportSize(landscape)
  await page.getByRole('button', { name: /^Перейти к сообщению,/ }).last().tap()
  const context = page.getByTestId('reply-context')
  await expect(context).toBeVisible()
  await input.fill('@')
  const suggestions = page.getByRole('button', { name: /^Упомянуть @/ })
  await expect(suggestions.first()).toBeInViewport()
  await expect.poll(() => context.evaluate(element => {
    const area = element.getBoundingClientRect()
    const original = element.querySelector('[data-testid^="message-"]')!.getBoundingClientRect()
    return area.height >= 56 && original.top >= area.top && original.top + 44 <= area.bottom
  })).toBe(true)
  await suggestions.last().tap()
  await expect(input).toHaveValue(/^@friend\d+ /)
  await button(page, 'Вернуться к ответу').tap()
  await expect(context).toHaveCount(0)
  await expect(input).toHaveValue(/^@friend\d+ /)
})

test('Отдельные ссылки удобно нажимать, ссылки внутри предложения сохраняют высоту строки', async ({ page }) => {
  const input = await openGroup(page)
  const addresses = ['https://a.example.test', 'https://b.example.test', 'https://c.test']
  const text = 'Детали\n' + addresses[0] + '\n' + addresses[1] + '\nСм. ' + addresses[2] + ' здесь'
  await input.fill(text)
  // Measure the acknowledged row. The optimistic row is replaced on delivery.
  const sent = page.waitForResponse(response => response.request().method() === 'POST' &&
    response.url().endsWith('/messages'))
  await button(page, 'Отправить').tap()
  const message = await (await sent).json()
  const links = page.getByTestId('message-' + message.message_id).getByRole('link')
  await expect(links).toHaveText(addresses)
  await expect(page.getByTestId('message-history')).toContainText(text)
  await links.first().scrollIntoViewIfNeeded()
  const [first, second, inline] = await links.evaluateAll(items => items.map(item => {
    item.addEventListener('click', event => {
      event.preventDefault()
      item.setAttribute('data-tapped', 'yes')
    })
    return item.getBoundingClientRect().toJSON()
  }))
  expect(Math.min(first.width, first.height, second.width, second.height)).toBeGreaterThanOrEqual(44)
  expect(second.top - first.bottom).toBeGreaterThanOrEqual(4)
  expect(inline.height).toBeLessThanOrEqual(22)
  const x = first.left + first.width / 2
  await page.touchscreen.tap(x, (first.bottom + second.top) / 2)
  await expect(page.locator('[data-tapped]')).toHaveCount(0)
  await page.touchscreen.tap(x, first.bottom - 3)
  await expect(links.nth(0)).toHaveAttribute('data-tapped', 'yes')
  await page.touchscreen.tap(x, second.top + 3)
  await expect(links.nth(1)).toHaveAttribute('data-tapped', 'yes')

  const long = 'https://long.example.test/' + 'W'.repeat(165)
  await input.fill(long)
  await button(page, 'Отправить').tap()
  const wrapped = page.getByRole('link', { name: long })
  await expect(wrapped).toBeVisible()
  await expect.poll(() => wrapped.evaluate(element => {
    const text = document.createRange()
    text.selectNodeContents(element)
    const lines = [...text.getClientRects()]
    const box = element.getBoundingClientRect()
    return box.left >= 0 && box.right <= innerWidth && lines.length > 1 &&
      lines.every(line => line.left >= box.left - 1 && line.right <= box.right + 1)
  })).toBe(true)
})
