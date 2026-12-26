import { expect, test } from '@playwright/test'
import { button, field } from './chat'
import { openFixture } from './fixture'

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
