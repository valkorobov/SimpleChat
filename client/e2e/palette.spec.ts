import { expect, test } from '@playwright/test'
import { paletteFor } from '../src/ui/colors'
import { button, field } from './chat'
import { rgb } from './colors'
import { openFixture, prepareFixture } from './fixture'

test('В обеих темах фон чата чёрно-белый, ссылка и упоминание выделены синим', async ({ page }) => {
  await openFixture(page)
  await page.getByRole('button', { name: /^Выходные в горах,/ }).click()
  const input = field(page, 'Сообщение')
  const url = 'https://links.example.test/map'
  await input.fill('@friend3')
  await button(page, 'Упомянуть @friend3').click()
  await input.fill('@friend3 посмотри ' + url)
  const sent = page.waitForResponse(response => response.request().method() === 'POST' &&
    response.url().endsWith('/messages'))
  await button(page, 'Отправить').click()
  const message = await (await sent).json()
  const row = page.getByTestId('message-' + message.message_id)
  const link = row.getByRole('link', { name: url })
  const mention = row.getByText('@friend3', { exact: true })
  await expect(link).toHaveCSS('text-decoration-line', 'underline')
  await expect(mention).toHaveCSS('font-weight', '600')

  // The scrolling history itself is transparent. Check the first surface painted behind it.
  const canvas = () => page.getByTestId('message-history').evaluate(history => {
    for (let node: Element | null = history; node; node = node.parentElement) {
      const color = getComputedStyle(node).backgroundColor
      if (color !== 'rgba(0, 0, 0, 0)') return color
    }
  })
  const black = 'rgb(0, 0, 0)'
  const white = 'rgb(255, 255, 255)'
  const inactive = page.getByRole('button', { name: /^Максим Лебедев,/ })
  await input.fill('Черновик')
  for (const colorScheme of ['light', 'dark'] as const) {
    const background = colorScheme === 'light' ? white : black
    for (const contrast of ['no-preference', 'more'] as const) {
      await page.emulateMedia({ colorScheme, contrast })
      const high = await page.evaluate(() => matchMedia('(prefers-contrast: more)').matches)
      const palette = paletteFor(colorScheme, high)
      await expect.poll(canvas).toBe(background)
      await expect(inactive).toHaveCSS('background-color', background)
      await expect(row.getByText(/посмотри/)).toHaveCSS('color', colorScheme === 'light' ? black : white)
      await expect(link).toHaveCSS('color', rgb(palette.accent))
      await expect(mention).toHaveCSS('color', rgb(palette.accent))
      await expect(page.locator('#message-bar')).toHaveCSS('border-top-color', rgb(palette.outline))
      await expect(input).toHaveValue('Черновик')
      await expect(input).toBeFocused()
    }
  }
})

test('Ошибку входа выделяют жирный текст и контур поля в обеих темах', async ({ page }) => {
  await prepareFixture(page)
  await button(page, 'Войти').click()
  const login = field(page, 'Логин')
  const error = page.getByRole('alert')
  await expect(login).toHaveAttribute('aria-invalid', 'true')
  await expect(error).toHaveCSS('font-weight', '700')
  for (const colorScheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme })
    const color = rgb(paletteFor(colorScheme, false).text)
    await expect(error).toHaveCSS('color', color)
    await expect(page.locator('[data-sc="field"]').filter({ has: login })).toHaveCSS('border-top-color', color)
  }
})

test('При нажатии «Удалить» меняется фон, а подпись сохраняет контраст', async ({ page }) => {
  await openFixture(page)
  await page.getByRole('button', { name: /^Выходные в горах,/ }).click()
  await button(page, 'Меню сообщения').last().click()
  await button(page, 'Удалить для всех').click()
  const confirm = button(page, 'Удалить')
  const label = confirm.getByText('Удалить', { exact: true })
  for (const colorScheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme })
    const palette = paletteFor(colorScheme, false)
    await expect(confirm).toHaveCSS('background-color', rgb(palette.text))
    await expect(label).toHaveCSS('color', rgb(palette.canvas))
    await confirm.hover()
    await page.mouse.down()
    try {
      await expect(confirm).toHaveCSS('background-color', rgb(palette.secondary))
      await expect(label).toHaveCSS('color', rgb(palette.canvas))
    } finally {
      await page.getByText('Удалить сообщение для всех?', { exact: true }).hover()
      await page.mouse.up()
    }
  }
  await button(page, 'Отмена').click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
})
