import { expect, test } from '@playwright/test'
import { button, field } from './chat'
import { openFixture, prepareFixture } from './fixture'

test('Наведение и нажатие различаются, инициалы профиля остаются непрозрачными', async ({ page }) => {
  await prepareFixture(page)
  await page.route('**/v1/profiles/*/avatar', route => route.fulfill({ status: 404 }))
  const check = async (label: string) => {
    const control = button(page, label)
    await page.mouse.move(1, 1)
    const initial = await control.evaluate(node => getComputedStyle(node).backgroundColor)
    await control.hover()
    await expect(control).not.toHaveCSS('box-shadow', 'none')
    await page.mouse.down()
    try {
      await expect(control).not.toHaveCSS('background-color', initial)
      await expect(control).toHaveCSS('opacity', '1')
    } finally { await page.mouse.move(1, 1); await page.mouse.up() }
  }
  await check('Войти')
  await field(page, 'Логин').fill('usermobile')
  await field(page, 'Пароль').fill('local-qa-test-only')
  await button(page, 'Войти').click()
  await check('Новый чат')
  const profile = button(page, 'Настройки')
  await expect(profile.getByText('АМ')).toBeVisible()
  await profile.hover()
  await page.mouse.down()
  try {
    await expect(profile).toHaveCSS('opacity', '1')
    await expect(profile).toHaveCSS('background-color', 'rgb(0, 100, 80)')
  } finally { await page.mouse.move(1, 1); await page.mouse.up() }
  await page.getByRole('button', { name: /^Выходные в горах,/ }).click()
  await button(page, 'Отправить').hover()
  await expect(button(page, 'Отправить')).toHaveCSS('box-shadow', 'none')
  await field(page, 'Сообщение').fill('Черновик')
  await check('Отправить')
  await expect(field(page, 'Сообщение')).toHaveValue('Черновик')
})

test('Границы поиска и реакций видны, выделение не совпадает с фоном сообщения', async ({ page, browserName }) => {
  await openFixture(page)
  await page.getByRole('button', { name: /^Выходные в горах,/ }).click()
  await button(page, 'Загрузить предыдущие сообщения').click()
  const search = page.locator('[data-sc="field"]').filter({ has: page.getByRole('searchbox') })
  const reaction = button(page, '❤️ 3').locator(':scope > div')
  for (const colorScheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme })
    const edge = colorScheme === 'light' ? 'rgb(107, 126, 119)' : 'rgb(140, 158, 151)'
    await expect(search).toHaveCSS('border-top-width', '1px')
    await expect(search).toHaveCSS('border-top-color', edge)
    await expect(reaction).toHaveCSS('border-top-color', edge)
    // WebKit does not expose computed ::selection styles.
    if (browserName === 'chromium') {
      const selected = await page.getByTestId('message-history').getByText('Встречаемся у вокзала в восемь?').evaluate(el => {
        const style = getComputedStyle(el, '::selection')
        return [style.backgroundColor, style.color]
      })
      expect(selected).toEqual(colorScheme === 'light'
        ? ['rgb(0, 100, 80)', 'rgb(255, 255, 255)'] : ['rgb(133, 227, 194)', 'rgb(16, 36, 29)'])
    }
  }
})

test('Стрелки и пробел выбирают тему, Tab выходит из группы', async ({ page }) => {
  await openFixture(page)
  await button(page, 'Настройки').click()
  const radio = (name: string) => page.getByRole('radio', { name, exact: true })
  await button(page, 'Изменить аватар').press('Tab')
  await expect(radio('Системная')).toBeFocused()
  for (const [key, name] of [
    ['ArrowDown', 'Светлая'], ['ArrowRight', 'Тёмная'], ['ArrowDown', 'Системная'],
    ['ArrowLeft', 'Тёмная'], ['ArrowUp', 'Светлая'],
  ]) {
    await page.keyboard.press(key)
    await expect(radio(name)).toBeFocused()
    await expect(radio(name)).toBeChecked()
  }
  await page.keyboard.press('Tab')
  await expect(button(page, 'Безопасность')).toBeFocused()
  await page.keyboard.press('Shift+Tab')
  await expect(radio('Светлая')).toBeFocused()
  await radio('Системная').press('Space')
  await expect(radio('Системная')).toBeChecked()
})

test('Выделение чата сохраняется при наведении на соседний чат, курсор отражает доступность отправки', async ({ page }) => {
  await openFixture(page)
  const active = page.getByRole('button', { name: /^Выходные в горах,/ })
  const other = page.getByRole('button', { name: /^Максим Лебедев,/ })
  await active.click()
  const skip = button(page, 'Перейти к вводу сообщения')
  await expect(skip).toHaveCSS('cursor', 'pointer')
  await skip.press('Enter')
  const input = field(page, 'Сообщение')
  await expect(input).toBeFocused()
  await other.hover()
  await expect(active).toHaveAttribute('aria-current', 'page')
  await expect(active.getByText('Выходные в горах')).toHaveCSS('font-weight', '700')
  await expect(other.getByText('Максим Лебедев')).toHaveCSS('font-weight', '500')
  const send = button(page, 'Отправить')
  await expect(send).toHaveCSS('cursor', 'not-allowed')
  await input.fill('Черновик')
  await expect(send).toHaveCSS('cursor', 'pointer')
})

test('Просмотр фото сохраняет тёмную палитру при наведении и фокусе', async ({ page }) => {
  await openFixture(page)
  await page.getByRole('button', { name: /^Команда студии,/ }).click()
  await button(page, 'Открыть Эскиз.png').click()
  const zoom = button(page, 'Увеличить')
  for (const colorScheme of ['light', 'dark'] as const) {
    for (const contrast of ['no-preference', 'more'] as const) {
      await page.emulateMedia({ colorScheme, contrast })
      await expect(page.locator('html')).toHaveCSS('color-scheme', colorScheme)
      const high = await page.evaluate(() => matchMedia('(prefers-contrast: more)').matches)
      await button(page, 'Закрыть').press('Tab')
      await expect(zoom).toBeFocused()
      await expect(zoom).toHaveCSS('outline-color', high ? 'rgb(208, 217, 255)' : 'rgb(166, 184, 255)')
      for (const label of ['Закрыть', 'Увеличить', 'Показать подпись']) {
        const control = button(page, label)
        await control.hover()
        await expect(control.locator('svg')).toHaveAttribute('stroke', high ? '#97FAD4' : '#85E3C2')
        await expect(control).toHaveCSS('background-color', high ? 'rgb(33, 47, 40)' : 'rgb(50, 62, 57)')
      }
    }
  }
})
