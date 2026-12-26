import { randomBytes } from 'node:crypto'
import { expect, test, type Locator, type Page } from '@playwright/test'
import { button, createGroup, expectOneBubble, field, register } from './chat'
import { invitePair } from './invites'

async function fits(page: Page) {
  const dialog = page.getByRole('dialog')
  await expect(dialog).toBeVisible()
  await expect.poll(() => dialog.evaluate(node => {
    const box = node.getBoundingClientRect()
    return box.left >= 0 && box.top >= 0 && box.right <= innerWidth && box.bottom <= innerHeight &&
      node.scrollWidth <= node.clientWidth + 1
  })).toBe(true)
}

async function escapeTo(page: Page, opener: Locator) {
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(opener).toBeFocused()
}

test('Ширина окна, история, прямые ссылки и фокус меню чатов и сообщений', async ({ page }) => {
  test.setTimeout(90_000)
  const [code] = invitePair('AI', 'AJ')
  await page.setViewportSize({ width: 320, height: 640 })
  await register(page, code, 'layout_' + randomBytes(6).toString('hex'), 'Нина')
  const url = await createGroup(page, 'Идеи для прогулки')
  const row = page.getByTestId('chat-row-' + url.split('/').pop())
  const input = field(page, 'Сообщение')
  const sidebar = page.getByTestId('chat-sidebar')
  const search = field(page, 'Поиск чатов')
  const bubble = page.getByTestId('message-history').getByLabel(/^Вы, До встречи,/)
  await input.fill('До встречи')
  await input.press('Enter')
  await expectOneBubble(page, 'Вы', 'До встречи')
  const draft = 'Черновик у перехода'
  await input.fill(draft)
  for (const width of [320, 839, 840, 1440]) {
    await page.setViewportSize({ width, height: 640 })
    await expect(input).toHaveValue(draft)
    if (width < 840) {
      await expect(sidebar).toBeHidden()
      await expect(button(page, 'К чатам')).toBeVisible()
    } else {
      await expect(sidebar).toHaveCSS('width', width === 840 ? '300px' : '380px')
      await expect(button(page, 'К чатам')).toHaveCount(0)
    }
    await bubble.press('Shift+F10')
    await fits(page)
    await expect(button(page, 'Поставить реакцию 👍')).toBeFocused()
    await page.keyboard.press('ArrowRight')
    await expect(button(page, 'Поставить реакцию ❤️')).toBeFocused()
    await escapeTo(page, bubble)
    await bubble.click({ button: 'right' })
    await fits(page)
    await escapeTo(page, bubble)
    if (width < 840) {
      await page.goBack()
      await expect(page).toHaveURL(/\/chats\/?$/)
      await expect(row).toBeFocused()
    }
    await search.fill('прогулки')
    if (width >= 840) {
      expect(await deliver(search, 'paste', ['список.txt'])).toBe(false)
      await expect(input).toHaveValue(draft)
    }
    await row.press('Shift+F10')
    await fits(page)
    await expect(button(page, 'Закрепить')).toBeFocused()
    await escapeTo(page, row)
    await row.click({ button: 'right' })
    await fits(page)
    if (width === 1440) {
      await page.setViewportSize({ width: 840, height: 420 })
      await fits(page)
      await page.setViewportSize({ width, height: 640 })
    }
    await escapeTo(page, row)
    await expect(search).toHaveValue('прогулки')
    await search.press('Escape')
    await expect(search).toHaveValue('')
    if (width < 840) await page.goForward()
    await expect(page).toHaveURL(url)
    await expect(input).toHaveValue(draft)
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBe(width)
  }
  await createGroup(page, 'Выставки')
  await expect(page).not.toHaveURL(url)
  await expect(button(page, 'Выставки')).toBeVisible()
  const next = page.url()
  await input.fill('Второй черновик')
  await button(page, 'Настройки').click()
  await fits(page)
  await page.goBack()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page).toHaveURL(url)
  await expect(input).toHaveValue(draft)
  await page.goForward()
  await expect(page).toHaveURL(next)
  await expect(input).toHaveValue('Второй черновик')
  await row.press('Shift+F10')
  await fits(page)
  await page.setViewportSize({ width: 839, height: 640 })
  await expect(sidebar).toBeHidden()
  await fits(page)
  await escapeTo(page, button(page, 'Выставки'))
  await button(page, 'К чатам').click()
  await expect(page).toHaveURL(/\/chats\/?$/)
  await expect(page.getByTestId('chat-row-' + next.split('/').pop())).toBeFocused()
  const direct = await page.context().newPage()
  await direct.setViewportSize({ width: 320, height: 540 })
  await direct.goto(url)
  await expectOneBubble(direct, 'Вы', 'До встречи')
  await button(direct, 'К чатам').click()
  await expect(direct).toHaveURL(/\/chats\/?$/)
  await expect(direct.getByRole('navigation')).toBeVisible()
  await direct.close()
})

// Use actual Tab navigation. Locator.press alone focuses a target even if the
// user can't reach it from the keyboard, e.g. behind a scrollable panel.
async function tabTo(page: Page, target: Locator) {
  await expect(target).toBeVisible()
  for (let step = 0; step < 50; step++) {
    if (await target.evaluate(node => document.activeElement === node)) break
    await page.keyboard.press('Tab')
  }
  await expect(target).toBeFocused({ timeout: 1000 })
  await expect(target).toBeInViewport()
}

async function tabThroughCommands(page: Page) {
  const actions = page.getByRole('dialog').locator(
    'button, [role="button"], [role="radio"][aria-checked="true"], [role="checkbox"], [role="switch"], input, textarea, a[href]')
  for (const action of await actions.all()) {
    if (await action.isVisible() && await action.isEnabled()) await tabTo(page, action)
  }
}

async function deliver(input: Locator, event: 'paste' | 'drop' | 'dragover', names: string[]) {
  return input.evaluate((node, { event, names }) => {
    const data = new DataTransfer()
    for (const name of names) data.items.add(new File(['Дорога к маяку'], name, { type: 'text/plain' }))
    const transfer = new Event(event, { bubbles: true, cancelable: true })
    Object.defineProperty(transfer, event === 'paste' ? 'clipboardData' : 'dataTransfer', { value: data })
    return !node.dispatchEvent(transfer)
  }, { event, names })
}

// A 1440 × 900 window at 200% has a layout viewport of 720 × 450 CSS pixels.
test.describe('Перекомпоновка при 200%', () => {
  test.use({ viewport: { width: 720, height: 450 }, deviceScaleFactor: 2 })

  test('Клавиатура, Escape, незавершённый ввод IME, вставка и перетаскивание файлов', async ({ page }) => {
    test.setTimeout(90_000)
    const [code] = invitePair('AK', 'AL')
    await register(page, code, 'keys_' + randomBytes(6).toString('hex'), 'Михаил')
    const press = async (label: string) => {
      await tabTo(page, button(page, label))
      await page.keyboard.press('Enter')
    }
    const settings = button(page, 'Настройки')
    await press('Настройки')
    await fits(page)
    await page.keyboard.press('Shift+Tab')
    await expect(button(page, 'Выйти из аккаунта')).toBeFocused()
    await page.keyboard.press('Tab')
    await expect(button(page, 'Закрыть')).toBeFocused()
    await tabThroughCommands(page)
    await press('Устройства')
    await expect(button(page, 'К настройкам')).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(button(page, 'Устройства')).toBeFocused()
    await tabTo(page, button(page, 'Выйти из аккаунта'))
    await escapeTo(page, settings)
    await press('Новый чат')
    await press('Создать группу')
    await tabTo(page, field(page, 'Название группы'))
    await page.keyboard.insertText('Фотографии')
    await press('Создать')
    const input = field(page, 'Сообщение')
    const caption = field(page, 'Подпись')
    const stickers = button(page, 'Стикеры')
    await press('Сведения о чате')
    await expect(button(page, 'Пригласить участника')).toBeVisible()
    await tabThroughCommands(page)
    await escapeTo(page, button(page, 'Сведения о чате'))
    await press('Перейти к вводу сообщения')
    await expect(input).toBeFocused()
    await page.keyboard.insertText('海')
    const sent: string[] = []
    let uploads = 0
    page.on('request', request => {
      if (request.method() !== 'POST') return
      const path = new URL(request.url()).pathname
      if (path.endsWith('/messages')) sent.push(path)
      if (path === '/v1/uploads') uploads++
    })
    // A real keypress inserts a newline in a textarea when no OS IME is
    // running. Model the Enter event consumed by the IME, including Safari's
    // last keydown after compositionend. The app must leave these keys alone.
    await input.dispatchEvent('compositionstart')
    await input.dispatchEvent('keydown', { key: 'Enter' })
    await input.dispatchEvent('compositionend')
    await input.dispatchEvent('keydown', { key: 'Enter', isComposing: true })
    await input.dispatchEvent('keydown', { key: 'Enter', keyCode: 229 })
    await expect(input).toHaveValue('海')
    await page.keyboard.press('Shift+Enter')
    await page.keyboard.insertText('Море')
    const draft = '海\nМоре'
    await expect(input).toHaveValue(draft)
    await tabTo(page, button(page, 'Прикрепить файл'))
    await press('Стикеры')
    await expect(page.getByRole('button', { name: /^Стикер / }).first()).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(stickers).toBeFocused()
    await expect(page.getByRole('button', { name: /^Стикер / })).toHaveCount(0)
    expect(await deliver(input, 'drop', ['первый.txt', 'второй.txt'])).toBe(true)
    await expect(page.getByText('Выберите один файл')).toBeVisible()
    expect(uploads).toBe(0)
    await press('Скрыть ошибку')
    expect(await deliver(input, 'paste', ['маяк.txt'])).toBe(true)
    await expect(caption).toHaveValue(draft)
    const ready = page.getByText('Файл готов', { exact: true })
    await expect(ready).toBeVisible({ timeout: 25_000 })
    expect(await deliver(caption, 'dragover', ['маршрут.txt'])).toBe(true)
    await expect(page.getByText('Отпустите файл, чтобы прикрепить')).toBeVisible()
    expect(await deliver(caption, 'drop', ['маршрут.txt'])).toBe(true)
    await expect(button(page, 'Заменить')).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(button(page, 'Заменить')).toHaveCount(0)
    await expect(page.getByText('маяк.txt', { exact: true })).toBeVisible()
    expect(uploads).toBe(1)
    await deliver(caption, 'drop', ['маршрут.txt'])
    await press('Заменить')
    await expect(page.getByText('маршрут.txt', { exact: true })).toBeVisible()
    await expect(ready).toBeVisible({ timeout: 25_000 })
    expect(uploads).toBe(2)
    expect(sent).toEqual([])
    await expect(caption).toHaveValue(draft)
    await press('Отправить')
    await expect(button(page, 'Скачать маршрут.txt')).toBeVisible()
    expect(sent).toHaveLength(1)
    const file = button(page, 'Скачать маршрут.txt')
    await tabTo(page, file)
    await page.keyboard.press('Shift+F10')
    await fits(page)
    await escapeTo(page, file)
    const menu = button(page, 'Меню сообщения')
    await press('Меню сообщения')
    await fits(page)
    await tabThroughCommands(page)
    await press('Удалить для всех')
    await tabTo(page, button(page, 'Удалить'))
    await escapeTo(page, menu)
    await expect(button(page, 'Скачать маршрут.txt')).toBeVisible()
  })
})

test.describe('Сенсорный экран', () => {
  test.use({ hasTouch: true, viewport: { width: 320, height: 640 } })

  test('Длинная ссылка, меню под пальцем и закрытие касанием снаружи', async ({ page, browserName }) => {
    const [code] = invitePair('AM', 'AN')
    await register(page, code, 'touch_' + randomBytes(6).toString('hex'), 'Лев')
    const url = await createGroup(page, 'Маршруты')
    const input = field(page, 'Сообщение')
    await input.fill('https://example.test/' + 'a'.repeat(240))
    await button(page, 'Отправить').tap()
    const menu = button(page, 'Меню сообщения')
    await expect(menu).toHaveCSS('opacity', '1')
    const link = page.getByTestId('message-history').getByText(/^https:\/\/example\.test\//)
    await expect.poll(() => link.evaluate(node => node.scrollWidth <= node.clientWidth + 1 &&
      node.getBoundingClientRect().right <= innerWidth)).toBe(true)
    await menu.tap()
    await fits(page)
    await page.touchscreen.tap(2, 2)
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await button(page, 'К чатам').tap()
    const row = page.getByTestId('chat-row-' + url.split('/').pop())
    await expect(row).toBeVisible()
    if (browserName === 'chromium') {
      // Only CDP exposes touchStart / touchEnd separately. The synthesized
      // click after release must neither dismiss the menu nor run an action.
      const session = await page.context().newCDPSession(page)
      const point = await row.evaluate(node => {
        const box = node.getBoundingClientRect()
        return { x: box.left + box.width / 2, y: box.top + box.height / 2 }
      })
      await session.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [point] })
      await fits(page)
      await session.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
      await session.detach()
    } else await row.click({ delay: 700 })
    await expect(button(page, 'Закрепить')).toBeVisible()
    await page.touchscreen.tap(2, 2)
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await row.tap()
    await expect(page).toHaveURL(url)
  })
})
