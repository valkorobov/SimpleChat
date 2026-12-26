import { expect, test, type Page } from '@playwright/test'
import { button, field } from './chat'
import { openFixture } from './fixture'

test.use({ viewport: { width: 320, height: 568 }, hasTouch: true })

// Check what a copy would contain without writing to the system clipboard.
async function expectReadable(page: Page, value: string) {
  const text = page.getByText(value, { exact: true })
  await text.scrollIntoViewIfNeeded()
  await text.selectText()
  const selection = await text.evaluate(element => {
    const selected = window.getSelection()!
    const lines = Array.from(selected.getRangeAt(0).getClientRects())
    const visible = lines.length > 0 && lines.every(line => [line.left + 1, line.right - 1].every(x =>
      element.contains(document.elementFromPoint(x, line.top + line.height / 2))))
    return { value: selected.toString(), visible }
  })
  expect(selection).toEqual({ value, visible: true })
}

test('Ключ TOTP целиком виден и выделяется без лишних символов', async ({ page }) => {
  await openFixture(page)
  await button(page, 'Настройки').tap()
  await button(page, 'Безопасность').tap()
  await button(page, 'Подключить TOTP').tap()
  await field(page, 'Текущий пароль').fill('local-qa-test-only')
  await button(page, 'Подтвердить паролем').tap()
  await expectReadable(page, 'EXAMPLE2EXAMPLE3EXAMPLE4EXAMPLE5')
})

test('IPv6 виден и выделяется полностью в списке устройств и в подтверждении', async ({ page }) => {
  await openFixture(page)
  await button(page, 'Настройки').tap()
  await button(page, 'Устройства').tap()
  const address = '2001:db8:1234:abcd:9876:fedc:face:5678'
  await expectReadable(page, address)
  await button(page, 'Завершить сессию').tap()
  await expect(page.getByText('Завершить выбранную сессию?')).toBeVisible()
  await expectReadable(page, address)
  await button(page, 'Отмена').tap()
  await expect(button(page, 'Завершить сессию')).toBeVisible()
})

async function tapGap(page: Page, above: string, below: string) {
  const first = button(page, above)
  const second = button(page, below)
  await second.scrollIntoViewIfNeeded()
  const top = (await first.boundingBox())!
  const bottom = (await second.boundingBox())!
  const gap = bottom.y - top.y - top.height
  expect(Math.min(top.height, bottom.height)).toBeGreaterThanOrEqual(48)
  expect(gap).toBeGreaterThanOrEqual(4)
  expect(gap).toBeLessThanOrEqual(8)
  const x = top.x + top.width / 2
  for (const y of [bottom.y - gap + 1, bottom.y - gap / 2, bottom.y - 1]) {
    await page.touchscreen.tap(x, y)
    await expect(first).toBeVisible()
    await expect(second).toBeVisible()
    await expect(button(page, 'Отмена')).toHaveCount(0)
  }
}

async function tapEdge(page: Page, name: string, edge: 'top' | 'bottom') {
  const action = button(page, name)
  await action.scrollIntoViewIfNeeded()
  const box = (await action.boundingBox())!
  await action.tap({ position: { x: box.width / 2, y: edge === 'top' ? 3 : box.height - 3 } })
}

test('Управление участником работает с клавиатуры и у краёв кнопок, касание между ними ничего не выбирает', async ({ page }) => {
  await openFixture(page)
  const roles: string[] = []
  await page.route('**/v1/chats/*/members/*', route => {
    roles.push(route.request().postDataJSON().role)
    return route.fulfill({ status: 204 })
  })
  await page.getByRole('button', { name: /^Выходные в горах,/ }).tap()
  await button(page, 'Сведения о чате').tap()
  await button(page, 'Участник @friend1').tap()
  await tapGap(page, 'Назначить администратором', 'Передать владение')
  await tapGap(page, 'Передать владение', 'Исключить из группы')
  expect(roles).toEqual([])
  await button(page, 'Назначить администратором').press('Tab')
  await expect(button(page, 'Передать владение')).toBeFocused()
  await page.keyboard.press('Enter')
  await button(page, 'Отмена').press('Enter')
  await expect(button(page, 'Передать владение')).toBeFocused()
  for (const side of ['top', 'bottom'] as const) {
    await tapEdge(page, 'Передать владение', side)
    await expect(page.getByText('Передать группу @friend1?')).toBeVisible()
    await button(page, 'Отмена').tap()
  }
  await tapEdge(page, 'Исключить из группы', 'top')
  await expect(button(page, 'Исключить')).toBeVisible()
  await button(page, 'Отмена').tap()
  await tapEdge(page, 'Назначить администратором', 'bottom')
  await expect(button(page, 'Участник @friend1')).toBeVisible()
  expect(roles).toEqual(['admin'])
})

test('Ответы на приглашение в доверенные контакты разделены нейтральным промежутком', async ({ page }) => {
  await openFixture(page)
  await page.route('**/v1/recovery', route => route.fulfill({ json: {
    contacts: [], requests: [], votes: [], remaining: 0, issued_at: null,
    trusted_for: [{ account_id: '00000000-0000-4000-8000-000000000101',
      username: 'friend2', display_name: 'Максим Лебедев', accepted: false }],
  } }))
  await button(page, 'Настройки').tap()
  await button(page, 'Безопасность').tap()
  await button(page, 'Восстановление доступа').tap()
  await tapGap(page, 'Принять приглашение', 'Отклонить')
  await tapEdge(page, 'Принять приглашение', 'bottom')
  await expect(page.getByText('Принять приглашение · @friend2')).toBeVisible()
  await button(page, 'Отмена').tap()
  await tapEdge(page, 'Отклонить', 'top')
  await expect(page.getByText('Отказаться от роли · @friend2')).toBeVisible()
})
