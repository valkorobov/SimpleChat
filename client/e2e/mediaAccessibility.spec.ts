import { expect, test } from '@playwright/test'
import { paletteFor } from '../src/ui/colors'
import { button } from './chat'
import { rgb } from './colors'
import { openFixture } from './fixture'

test('Стрелки открывают все края увеличенного фото, Page Down прокручивает подпись', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 568 })
  await openFixture(page)
  await page.getByRole('button', { name: /^Команда студии,/ }).click()
  const open = button(page, 'Открыть Эскиз.png')
  await open.press('Enter')
  const dialog = page.getByRole('dialog', { name: 'Просмотр фото' })
  await expect(dialog.getByRole('img', { name: 'Фото' })).toHaveCount(1)
  const pan = dialog.getByRole('region', { name: 'Область фото' })
  await expect(pan).not.toHaveAttribute('tabindex', '0')
  const image = await dialog.getByRole('img', { name: 'Фото' }).elementHandle()
  await button(page, 'Увеличить').press('Enter')
  await page.keyboard.press('Tab')
  await expect(pan).toBeFocused()
  expect(await image.evaluate(node => node.isConnected)).toBe(true)
  await expect(pan).toHaveCSS('outline-style', 'solid')
  await expect(pan).toHaveCSS('outline-offset', '-4px')
  await expect.poll(() => pan.evaluate(node => node.scrollLeft > 0 && node.scrollTop > 0)).toBe(true)
  for (const key of ['ArrowLeft', 'ArrowUp', 'ArrowRight', 'ArrowDown']) {
    await expect.poll(async () => {
      await page.keyboard.press(key)
      return pan.evaluate((node, key) => {
        if (key === 'ArrowLeft') return node.scrollLeft
        if (key === 'ArrowUp') return node.scrollTop
        if (key === 'ArrowRight') return node.scrollWidth - node.clientWidth - node.scrollLeft
        return node.scrollHeight - node.clientHeight - node.scrollTop
      }, key)
    }, { intervals: [100] }).toBeLessThanOrEqual(1)
  }
  await page.keyboard.press('Tab')
  await expect(button(page, 'Показать подпись')).toBeFocused()
  await page.keyboard.press('Enter')
  const caption = dialog.getByRole('region', { name: 'Подпись' })
  await page.keyboard.press('Tab')
  await expect(caption).toBeFocused()
  await expect(caption).toHaveCSS('outline-style', 'solid')
  await expect(caption).toHaveCSS('outline-offset', '-4px')
  await expect(caption).toHaveJSProperty('scrollTop', 0)
  await page.keyboard.press('PageDown')
  await expect.poll(() => caption.evaluate(node => node.scrollHeight - node.clientHeight - node.scrollTop))
    .toBeLessThanOrEqual(1)
  await page.keyboard.press('Escape')
  await expect(open).toBeFocused()
})

test('Число переданных байтов и доступный процент совпадают до конца или отмены', async ({ page, browserName }) => {
  await openFixture(page)
  await page.getByRole('button', { name: /^Максим Лебедев,/ }).click()
  const url = new URL('/fixture/bytes', page.url()).href
  await page.route('**/v1/uploads', route => route.fulfill({ status: 201,
    json: { upload_id: '1', asset_id: '2', headers: {}, put_url: url } }))
  await page.route('**/v1/uploads/1', route => route.fulfill({ status: 204 }))
  // Tiny local files may finish in a single event. Emit a partial transfer
  // deterministically and hold the PUT response while inspecting the meter.
  await page.evaluate(() => {
    const send = XMLHttpRequest.prototype.send
    XMLHttpRequest.prototype.send = function (body) {
      if (body instanceof File) {
        this.upload.dispatchEvent(new ProgressEvent('progress', { loaded: 3, total: body.size }))
        this.upload.onprogress = null
      }
      send.call(this, body)
    }
  })
  const meter = page.getByRole('progressbar', { name: 'Загрузка' })
  for (const outcome of ['ready', 'failed', 'cancel']) {
    const release = Promise.withResolvers<void>()
    await page.route(url, async route => {
      await release.promise
      await route.fulfill({ status: 200 })
    }, { times: 1 })
    await page.route('**/v1/uploads/1/complete', route => route.fulfill({ json: { status: outcome } }), { times: 1 })
    const [picker] = await Promise.all([page.waitForEvent('filechooser'), button(page, 'Прикрепить файл').click()])
    await picker.setFiles({ name: 'sample.txt', mimeType: 'text/plain', buffer: Buffer.from('1234567') })
    try {
      await expect(page.getByText('3 Б / 7 Б', { exact: true })).toBeVisible()
      await expect(meter).toHaveAttribute('aria-valuemin', '0')
      await expect(meter).toHaveAttribute('aria-valuemax', '100')
      await expect(meter).toHaveAttribute('aria-valuenow', '42')
      await expect(meter).toHaveAttribute('aria-valuetext', '42 %')
      if (outcome === 'ready') {
        for (const colorScheme of ['light', 'dark'] as const) {
          await page.emulateMedia({ colorScheme, contrast: 'more' })
          await expect(page.locator('html')).toHaveCSS('color-scheme', colorScheme)
          await expect(page.locator('html')).toHaveAttribute('data-high-contrast', 'true')
          const palette = paletteFor(colorScheme, true)
          await expect(meter).toHaveCSS('background-color', rgb(palette.surface))
          await expect(meter.locator('div')).toHaveCSS('background-color', rgb(palette.accent))
        }
        if (browserName === 'chromium') {
          await page.emulateMedia({ forcedColors: 'active' })
          await expect(meter).toHaveCSS('forced-color-adjust', 'none')
          await expect.poll(() => meter.evaluate(node =>
            getComputedStyle(node).backgroundColor !== getComputedStyle(node.firstElementChild!).backgroundColor)).toBe(true)
        }
      }
      if (outcome === 'cancel') await button(page, 'Отменить загрузку').click()
    } finally { release.resolve() }
    await expect(meter).toHaveCount(0)
    if (outcome === 'ready') {
      await expect(page.getByRole('status').filter({ hasText: 'Файл готов' })).toBeVisible()
      await button(page, 'Убрать вложение').click()
    } else if (outcome === 'failed') {
      await expect(page.getByRole('status').filter({ hasText: 'Не удалось загрузить файл.' })).toBeVisible()
      await button(page, 'Отменить загрузку').click()
    }
    await expect(page.getByText('sample.txt')).toHaveCount(0)
  }
})

test('Стикеры сообщают о загрузке без вращения и позволяют повторить запрос', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await openFixture(page)
  await page.getByRole('button', { name: /^Максим Лебедев,/ }).click()
  const release = Promise.withResolvers<void>()
  await page.route('**/v1/sticker-packs', async route => {
    await release.promise
    await route.fulfill({ status: 503 })
  }, { times: 1 })
  const footer = page.getByTestId('thread-footer')
  const loading = footer.getByRole('status').filter({ hasText: 'Загружаем стикеры…' })
  try {
    await button(page, 'Стикеры').click()
    await expect(loading).toBeVisible()
    await expect(footer.getByRole('progressbar')).toHaveCount(0)
    expect(await footer.evaluate(node => node.getAnimations({ subtree: true })
      .some(animation => animation.effect?.getTiming().iterations === Infinity))).toBe(false)
  } finally { release.resolve() }
  await expect(footer.getByRole('alert')).toBeVisible()
  await expect(loading).toHaveCount(0)
  await button(page, 'Попробовать снова').click()
  await expect(footer.getByText('Нет доступных стикеров.')).toBeVisible()
  await expect(loading).toHaveCount(0)
})
