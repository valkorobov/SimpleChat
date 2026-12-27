import { expect, test } from '@playwright/test'
import { paletteFor } from '../src/ui/colors'
import { button } from './chat'
import { rgb } from './colors'
import { openFixture } from './fixture'

const id = (n: number) => '00000000-0000-4000-8000-' + String(n).padStart(12, '0')

test('Стикеры сохраняют названия при загрузке, ошибке и без записи в наборе', async ({ page }) => {
  await openFixture(page)
  const stickers = [
    { sticker_id: 'sun', label: 'Солнечного дня' },
    { sticker_id: 'moon', label: 'Спокойной ночи' },
  ]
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

test.describe('Вложения на узком экране', () => {
  test.use({ hasTouch: true, viewport: { width: 320, height: 568 } })

  test('После увеличения и поворота доступны все края фотографии', async ({ page }) => {
    await openFixture(page)
    await page.getByRole('button', { name: /^Команда студии,/ }).tap()
    await button(page, 'Открыть Эскиз.png').tap()
    const pan = page.getByTestId('photo-pan')
    await expect(page.getByTestId('viewer-image')).toBeVisible()
    await button(page, 'Увеличить').tap()
    for (const [width, height] of [[320, 568], [568, 320], [390, 844], [840, 1024]]) {
      await page.setViewportSize({ width, height })
      await expect.poll(() => pan.evaluate(node => {
        const image = node.querySelector('[data-testid="viewer-image"]')!.getBoundingClientRect()
        const stage = node.getBoundingClientRect()
        return Math.abs(image.width - 2 * Math.min(stage.width, stage.height * 1.5)) < 1 &&
          Math.abs(image.x + image.width / 2 - stage.x - stage.width / 2) <= 1 &&
          Math.abs(image.y + image.height / 2 - stage.y - stage.height / 2) <= 1
      })).toBe(true)
      const edges = await pan.evaluate(node => {
        const image = node.querySelector('[data-testid="viewer-image"]')!
        const stage = node.getBoundingClientRect()
        node.scrollTo(0, 0)
        const start = image.getBoundingClientRect()
        node.scrollTo(node.scrollWidth, node.scrollHeight)
        const end = image.getBoundingClientRect()
        return [stage.left - start.left, stage.top - start.top, end.right - stage.right, end.bottom - stage.bottom]
      })
      expect(Math.max(...edges)).toBeLessThanOrEqual(1)
    }
    await button(page, 'Уменьшить').tap()
    await button(page, 'Закрыть').tap()
  })

  test('Раскрытая подпись не перекрывает повторную загрузку фото', async ({ page }) => {
    await openFixture(page)
    let attempts = 0
    await page.route('**/v1/messages/*/attachment?variant=content', route => {
      attempts++
      return route.fulfill({ status: 503 })
    })
    await page.getByRole('button', { name: /^Команда студии,/ }).tap()
    await button(page, 'Открыть Эскиз.png').tap()
    const retry = button(page, 'Открыть снова')
    await expect(retry).toBeVisible()
    await button(page, 'Показать подпись').tap()
    for (const [width, height] of [[568, 320], [680, 300], [600, 280]]) {
      await page.setViewportSize({ width, height })
      await expect(button(page, 'Свернуть подпись')).toBeVisible()
      for (const y of [3, 24, 45]) {
        const before = attempts
        await retry.tap({ position: { x: 80, y } })
        await expect.poll(() => attempts).toBe(before + 1)
        await expect(retry).toBeVisible()
      }
    }
    expect(attempts).toBe(10)
  })

  test('Длинное имя документа сохраняет значок, расширение и полное название', async ({ page }) => {
    await openFixture(page)
    const names = ['a.txt', 'План.txt', 'Финальный_план_поездки_на_майские_праздники_2027.txt', 'W'.repeat(251) + '.txt']
    await page.route('**/v1/chats/*/messages', route => route.fulfill({ json: {
      membership_id: id(304), snapshot_seq: '8', has_more: false,
      items: names.map((name, i) => ({
        kind: 'file', chat_id: id(204), sender_id: id(104), message_id: id(500 + i),
        created_seq: String(i + 5), updated_seq: String(i + 5), created_at: new Date().toISOString(),
        text: '', can_edit: false, can_delete: false, content_version: 1,
        attachment: { asset_id: id(5 + i), name, mime: 'text/plain', size: 37, has_preview: false },
      })),
    } }))
    await page.getByRole('button', { name: /^Кира Орлова,/ }).tap()
    for (const width of [320, 390, 840]) {
      await page.setViewportSize({ width, height: 568 })
      for (const name of names) {
        const file = button(page, 'Скачать ' + name)
        await expect(file.locator('svg')).toHaveCSS('width', '24px')
        await expect(file.locator('svg')).toHaveCSS('height', '24px')
        const extension = file.getByText('.txt', { exact: true })
        await expect(extension).toBeVisible()
        expect(await extension.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true)
      }
    }
    const loading = Promise.withResolvers<void>()
    await page.route('**/v1/messages/*/attachment?variant=content', async route => {
      await loading.promise
      await route.fulfill({ status: 503 })
    })
    const file = button(page, 'Скачать ' + names[2])
    await page.setViewportSize({ width: 320, height: 568 })
    try {
      await file.tap()
      await expect(file).toHaveAttribute('aria-busy', 'true')
      await expect(file.getByText('Скачиваем файл…')).toBeVisible()
      const slot = file.getByTestId('download-icon')
      await expect(slot).toHaveCSS('width', '24px')
      await expect(slot).toHaveCSS('height', '24px')
    } finally { loading.resolve() }
    await expect(file.locator('svg')).toHaveCSS('width', '24px')
  })
})

test('Нажатие «Отправить файлом» меняет фон, сохраняя непрозрачный текст', async ({ page }) => {
  await openFixture(page)
  await page.getByRole('button', { name: /^Максим Лебедев,/ }).click()
  await page.route('**/v1/uploads', route => route.fulfill({ status: 503, json: { code: 'unavailable' } }))
  const [picker] = await Promise.all([page.waitForEvent('filechooser'), button(page, 'Прикрепить файл').click()])
  await picker.setFiles('assets/icon-ios.png')
  const original = button(page, 'Отправить файлом')
  for (const colorScheme of ['light', 'dark'] as const) {
    const palette = paletteFor(colorScheme, false)
    await page.emulateMedia({ colorScheme })
    await expect(page.locator('html')).toHaveCSS('color-scheme', colorScheme)
    await original.hover()
    await page.mouse.down()
    try {
      await expect(original).toHaveCSS('opacity', '1')
      await expect(original).toHaveCSS('background-color', rgb(palette.pressed))
      await expect(original.getByText('Отправить файлом')).toHaveCSS('color', rgb(palette.accent))
    } finally {
      await page.mouse.move(1, 1)
      await page.mouse.up()
    }
  }
})
