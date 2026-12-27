import { randomBytes } from 'node:crypto'
import { expect, test } from '@playwright/test'
import { button, createGroup, field, register } from './chat'
import { invitePair } from './invites'

test('Системное оформление и выбор темы в настройках сохраняют черновик открытого чата', async ({ page, browserName }) => {
  const normal = { reducedMotion: 'no-preference', contrast: 'no-preference' } as const
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ ...normal, colorScheme: 'light' })
  const [invite] = invitePair('Y', 'Z')
  await register(page, invite, 'theme_' + randomBytes(6).toString('hex'), 'Вера')
  const url = await createGroup(page, 'Обсуждение')
  const html = page.locator('html')
  const input = field(page, 'Сообщение')
  const draft = 'Встретимся завтра'
  await expect(html).toHaveCSS('color-scheme', 'light')
  await input.fill(draft)
  await expect(input).toBeFocused()
  const light = await input.evaluate(node => getComputedStyle(node).color)

  const bar = page.locator('#message-bar')
  if (browserName === 'chromium') {
    const session = await page.context().newCDPSession(page)
    for (const value of ['reduce', 'no-preference']) {
      await session.send('Emulation.setEmulatedMedia', {
        features: [{ name: 'prefers-reduced-transparency', value }, { name: 'prefers-color-scheme', value: 'light' }],
      })
      if (value === 'reduce') await expect(bar).toHaveCSS('backdrop-filter', 'none')
      else await expect(bar).not.toHaveCSS('backdrop-filter', 'none')
      await expect(input).toBeFocused()
      await expect(input).toHaveValue(draft)
    }
    await session.detach()
  }

  await page.emulateMedia({ ...normal, colorScheme: 'dark' })
  await expect(html).toHaveCSS('color-scheme', 'dark')
  await expect(input).not.toHaveCSS('color', light)
  await expect(input).toBeFocused()
  await expect(input).toHaveValue(draft)
  const dark = await input.evaluate(node => getComputedStyle(node).color)
  const edge = await bar.evaluate(node => getComputedStyle(node).borderTopColor)

  await page.emulateMedia({ colorScheme: 'dark', reducedMotion: 'reduce', contrast: 'more' })
  // Some WebKit builds accept emulation options without activating the media query.
  const support = await page.evaluate(() => ({
    motion: matchMedia('(prefers-reduced-motion: reduce)').matches,
    contrast: matchMedia('(prefers-contrast: more)').matches,
  }))
  const expectPreferences = async (active: boolean) => {
    if (browserName !== 'webkit' || support.motion)
      await expect(html).toHaveAttribute('data-reduce-motion', String(active))
    if (browserName !== 'webkit' || support.contrast)
      await expect(html).toHaveAttribute('data-high-contrast', String(active))
  }
  await expectPreferences(true)
  if (support.contrast) {
    await expect(input).toHaveCSS('color', dark)
    await expect(bar).not.toHaveCSS('border-top-color', edge)
    await expect(bar).toHaveCSS('backdrop-filter', 'none')
  }
  await expect(input).toBeFocused()
  await page.keyboard.insertText('?')
  await expect(input).toHaveValue(draft + '?')
  await page.emulateMedia({ ...normal, colorScheme: 'dark' })
  await expectPreferences(false)
  await expect(input).toHaveCSS('color', dark)
  await expect(bar).toHaveCSS('border-top-color', edge)
  await expect(input).toBeFocused()

  const radio = (name: string) => page.getByRole('radio', { name, exact: true })
  const choose = async (current: string, next: string, scheme: string, color: string) => {
    await button(page, 'Настройки').click()
    await expect(radio(current)).toBeChecked()
    await radio(next).click()
    await expect(radio(next)).toBeChecked()
    if (next === 'Системная') await page.keyboard.press('Escape')
    else await button(page, 'Закрыть').click()
    await expect(radio(next)).toHaveCount(0)
    await expect(page).toHaveURL(url)
    await expect(html).toHaveCSS('color-scheme', scheme)
    await expect(input).toHaveCSS('color', color)
    await expect(input).toHaveValue(draft + '?')
  }
  await choose('Системная', 'Светлая', 'light', light)
  await page.emulateMedia({ ...normal, colorScheme: 'light' })
  await choose('Светлая', 'Тёмная', 'dark', dark)
  await choose('Тёмная', 'Системная', 'light', light)
})
