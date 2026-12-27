import { expect, test, type Page } from '@playwright/test'
import { button, field } from './chat'
import { openFixture, prepareFixture } from './fixture'

async function checkLabels(page: Page, names: string[]) {
  for (const name of names) {
    const input = field(page, name)
    expect(await input.evaluate((node: HTMLInputElement) =>
      Array.from(node.labels ?? [], label => label.textContent))).toEqual([name])
    await page.locator('label').filter({ hasText: name }).click()
    await expect(input).toBeFocused()
  }
}

test('На маленьком экране видны все варианты входа, подписи связаны с полями', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 568 })
  await prepareFixture(page)
  const heading = page.getByRole('heading', { level: 1 })
  await expect(heading).toHaveText('Вход в аккаунт')
  await expect(page.getByRole('main')).toBeVisible()
  for (const name of ['Войти', 'Войти с ключом доступа', 'Восстановить доступ', 'У меня есть приглашение']) {
    await expect(button(page, name)).toBeInViewport({ ratio: 1 })
  }
  await checkLabels(page, ['Логин', 'Пароль'])
  await page.route('**/v1/passkeys/options', route => route.fulfill({ status: 503, json: { code: 'unavailable' } }))
  await button(page, 'Войти с ключом доступа').click()
  await expect(page.getByRole('alert')).toBeVisible()
  await expect(button(page, 'Войти')).toBeEnabled()
  await button(page, 'Войти').click()
  await expect(field(page, 'Логин')).toBeFocused()
  await button(page, 'У меня есть приглашение').click()
  await expect(heading).toHaveText('Регистрация по приглашению')
  await checkLabels(page, ['Код приглашения', 'Логин', 'Пароль', 'Публичное имя', 'Отображаемое имя'])
  await button(page, 'Вернуться ко входу').click()
  await button(page, 'Восстановить доступ').click()
  await expect(heading).toHaveText('Восстановить доступ')
  await expect(page.getByRole('heading', { name: 'Восстановить доступ' })).toHaveCount(1)
  await expect(page.getByRole('heading', { level: 2, name: 'Как подтвердить заявку?' })).toBeVisible()
  await checkLabels(page, ['Приватный логин'])
  await expect(field(page, 'Приватный логин')).toHaveAttribute('autocomplete', 'username')
})

test('Подписи остаются видимыми после ввода и переводят фокус на нужное поле', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 568 })
  await openFixture(page)
  await field(page, 'Поиск чатов').fill('Выходные')
  await checkLabels(page, ['Поиск чатов'])
  await button(page, 'Новый чат').click()
  const search = field(page, 'Поиск по имени')
  await search.fill('a')
  await checkLabels(page, ['Поиск по имени'])
  await search.press('Enter')
  await expect(search).toHaveAccessibleDescription(/от 4 до 32/)
  await button(page, 'Создать группу').click()
  await field(page, 'Название группы').fill('Клуб')
  await field(page, 'Описание').fill('Походы по выходным')
  await checkLabels(page, ['Название группы', 'Описание'])
  await page.keyboard.press('Escape')
  await page.keyboard.press('Escape')
  await page.getByRole('button', { name: /^Выходные в горах,/ }).click()
  const input = field(page, 'Сообщение')
  await input.fill('Черновик')
  await checkLabels(page, ['Сообщение'])
  expect((await input.locator('..').boundingBox())!.height).toBeGreaterThanOrEqual(44)
  await expect(input).toHaveValue('Черновик')
  await input.fill('я'.repeat(4097))
  await expect(input).toHaveAttribute('aria-invalid', 'true')
  await expect(input).toHaveAccessibleDescription(/1/)
})

test('При уменьшении движения загрузка устройств сопровождается текстом и сменяется повторной попыткой', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await openFixture(page)
  const hold = Promise.withResolvers<void>()
  await page.route('**/v1/sessions', async route => {
    await hold.promise
    await route.fulfill({ status: 503 })
  }, { times: 1 })
  await button(page, 'Настройки').click()
  const dialog = page.getByRole('dialog')
  try {
    await button(page, 'Устройства').click()
    await expect(dialog.getByRole('status')).toHaveText('Загружаем устройства')
    await expect(dialog.getByRole('progressbar')).toHaveCount(0)
    expect(await dialog.evaluate(node => node.getAnimations({ subtree: true })
      .some(animation => animation.effect?.getTiming().iterations === Infinity))).toBe(false)
  } finally { hold.resolve() }
  await expect(dialog.getByRole('alert')).toBeVisible()
  await expect(dialog.getByRole('status')).toHaveCount(0)
  await button(page, 'Попробовать снова').click()
  await expect(button(page, 'Завершить сессию')).toBeVisible()
})

test('Загрузка чатов сменяется ошибкой и повторной попыткой, у поиска есть роль поля', async ({ page }) => {
  await prepareFixture(page)
  const pending = Promise.withResolvers<void>()
  let failures = 0
  await page.route('**/v1/chats?include_saved=true', async route => {
    await pending.promise
    await route.fulfill({ status: 503, json: { code: 'unavailable' } })
    failures++
  })
  await field(page, 'Логин').fill('usermobile')
  await field(page, 'Пароль').fill('local-qa-test-only')
  await button(page, 'Войти').click()
  const loading = page.getByRole('status').filter({ hasText: 'Загружаем чаты' })
  try {
    await expect(loading).toBeVisible()
  } finally {
    pending.resolve()
  }
  // The socket's ready event refreshes the initial snapshot. Keep both
  // requests offline so that only the user's retry can restore the list.
  await expect.poll(() => failures).toBeGreaterThanOrEqual(2)
  const retry = button(page, 'Попробовать снова')
  await expect(retry).toBeVisible()
  await expect(loading).toHaveCount(0)
  await page.unroute('**/v1/chats?include_saved=true')
  await retry.click()
  const row = page.getByRole('button', { name: /^Максим Лебедев,/ })
  await expect(row).toBeVisible()
  await expect(loading).toHaveCount(0)
  const search = page.getByRole('searchbox', { name: 'Поиск чатов' })
  await search.fill('проба')
  await expect(row).toHaveCount(0)
  await search.press('Escape')
  await expect(row).toBeVisible()
})

test('При изменении ширины заголовок переписки остаётся главным', async ({ page }) => {
  await openFixture(page)
  const heading = page.getByRole('heading', { level: 1 })
  await expect(heading).toHaveText('Чаты')
  await page.getByRole('button', { name: /^Максим Лебедев,/ }).click()
  for (const width of [840, 839, 320, 1280]) {
    await page.setViewportSize({ width, height: 680 })
    await expect(heading).toHaveAccessibleName('Максим Лебедев')
    await expect(page.getByRole('heading', { level: 2 }).first()).toBeVisible()
    await expect(button(page, 'Максим Лебедев')).toBeVisible()
  }
})

test('При отмене скрытия и блокировки фокус возвращается на команду', async ({ page }) => {
  await openFixture(page)
  const row = page.getByRole('button', { name: /^Максим Лебедев,/ })
  await row.press('Shift+F10')
  const cancel = button(page, 'Отмена')
  await expect(page.getByRole('dialog')).toBeVisible()
  await page.keyboard.press('End')
  await page.keyboard.press('ArrowUp')
  for (const name of ['Скрыть диалог', 'Заблокировать']) {
    const command = button(page, name)
    await expect(command).toBeFocused()
    await page.keyboard.press('Enter')
    await expect(cancel).toBeFocused()
    await page.keyboard.press('Enter')
    await expect(command).toBeFocused()
    if (name === 'Скрыть диалог') await page.keyboard.press('ArrowDown')
  }
  await page.keyboard.press('Escape')
  await expect(row).toBeFocused()
})
