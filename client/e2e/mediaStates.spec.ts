import { expect, test } from '@playwright/test'
import { button } from './chat'
import { openFixture } from './fixture'

test('Стикеры сохраняют названия при загрузке, ошибке и без записи в наборе', async ({ page }) => {
  await openFixture(page)
  const stickers = [
    { sticker_id: 'sun', label: 'Солнечного дня' },
    { sticker_id: 'moon', label: 'Спокойной ночи' },
  ]
  const id = (n: number) => '00000000-0000-4000-8000-' + String(n).padStart(12, '0')
  await page.route('**/v1/chats/*/messages', route => route.fulfill({ json: {
    membership_id: id(301), snapshot_seq: '8', has_more: false,
    items: ['sun', 'moon', 'retired'].map((sticker_id, i) => ({
      kind: 'sticker', sticker_id, chat_id: id(201), sender_id: id(101), message_id: id(500 + i),
      created_seq: String(i + 6), updated_seq: String(i + 6), created_at: new Date().toISOString(),
      text: '', can_edit: false, can_delete: false, content_version: 1,
    })),
  } }))
  await page.route('**/v1/sticker-packs', route => route.fulfill({
    json: { items: [{ name: 'SimpleChat', version: 1, stickers }] },
  }))
  const loading = Promise.withResolvers<void>()
  await page.route('**/v1/stickers/**', async route => {
    await loading.promise
    if (new URL(route.request().url()).pathname.endsWith('/sun')) {
      return route.fulfill({ path: 'assets/icon-ios.png' })
    }
    return route.fulfill({ status: 503 })
  })
  await page.getByRole('button', { name: /^Максим Лебедев,/ }).click()
  const history = page.getByTestId('message-history')
  const sun = history.getByLabel(/^Максим Лебедев, Стикер Солнечного дня,/)
  const moon = history.getByLabel(/^Максим Лебедев, Стикер Спокойной ночи,/)
  try {
    await expect(sun).toBeVisible()
    await expect(moon).toBeVisible()
  } finally { loading.resolve() }
  await expect.poll(() => sun.locator('img').evaluate(image => (image as HTMLImageElement).naturalWidth)).toBeGreaterThan(0)
  await expect(moon.getByText('Стикер Спокойной ночи', { exact: true })).toBeVisible()
  await expect(history.getByLabel(/^Максим Лебедев, Стикер,/).getByText('Стикер', { exact: true })).toBeVisible()
})

test('Нажатие «Отправить файлом» меняет фон, сохраняя непрозрачный текст', async ({ page }) => {
  await openFixture(page)
  await page.getByRole('button', { name: /^Максим Лебедев,/ }).click()
  await page.route('**/v1/uploads', route => route.fulfill({ status: 503, json: { code: 'unavailable' } }))
  const [picker] = await Promise.all([page.waitForEvent('filechooser'), button(page, 'Прикрепить файл').click()])
  await picker.setFiles('assets/icon-ios.png')
  const original = button(page, 'Отправить файлом')
  for (const [colorScheme, foreground, background] of [
    ['light', 'rgb(0, 100, 80)', 'rgb(225, 233, 229)'],
    ['dark', 'rgb(133, 227, 194)', 'rgb(50, 62, 57)'],
  ] as const) {
    await page.emulateMedia({ colorScheme })
    await expect(page.locator('html')).toHaveCSS('color-scheme', colorScheme)
    await original.hover()
    await page.mouse.down()
    try {
      await expect(original).toHaveCSS('opacity', '1')
      await expect(original).toHaveCSS('background-color', background)
      await expect(original.getByText('Отправить файлом')).toHaveCSS('color', foreground)
    } finally {
      await page.mouse.move(1, 1)
      await page.mouse.up()
    }
  }
})
