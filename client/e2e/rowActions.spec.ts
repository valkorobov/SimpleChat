import { randomBytes } from 'node:crypto'
import { expect, test } from '@playwright/test'
import { button, createGroup, expectOneBubble, field, find, register } from './chat'
import { invitePair } from './invites'

test('Закрепление из списка, сохранение активной переписки и действия с архивом', async ({
  browser, page, baseURL,
}) => {
  const [first, second] = invitePair('U', 'V')
  const suffix = randomBytes(6).toString('hex')
  const peer = await browser.newContext({ baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' })
  try {
    const name = 'peer_' + suffix
    const vera = await peer.newPage()
    await page.setViewportSize({ width: 1440, height: 900 })
    await Promise.all([
      register(page, first, 'writer_' + suffix, 'Нина'),
      register(vera, second, name, 'Вера'),
    ])
    await page.bringToFront()
    await button(page, 'Новый чат').click()
    await find(page, name)
    await button(page, 'Открыть чат').click()
    await expect(page).toHaveURL(/\/chats\/[0-9a-f-]{36}$/)
    const direct = new URL(page.url()).pathname
    const rowId = 'chat-row-' + direct.split('/').pop()
    const row = page.getByTestId(rowId)
    const rows = page.getByTestId(/^chat-row-/)
    const change = async (label: string, patch: object) => {
      const [response] = await Promise.all([
        page.waitForResponse(res => new URL(res.url()).pathname === '/v1' + direct + '/preferences'
          && res.request().method() === 'PATCH', { timeout: 10_000 }),
        button(page, label).click(),
      ])
      expect(response.status()).toBe(204)
      expect(response.request().postDataJSON()).toEqual(patch)
      expect(await response.request().headerValue('x-membership-id')).toMatch(/^[0-9a-f-]{36}$/)
      await expect(button(page, label)).toHaveCount(0)
    }

    await field(page, 'Сообщение').fill('До встречи')
    await button(page, 'Отправить').click()
    await expectOneBubble(page, 'Вы', 'До встречи')
    await page.goto('/chats')
    const groupURL = await createGroup(page, 'Планы')
    await field(page, 'Сообщение').fill('Черновик группы')
    await expect(rows.nth(1)).toHaveAttribute('data-testid', rowId)
    await row.click({ delay: 700 })
    await expect(button(page, 'Скрыть диалог')).toBeVisible()
    await change('Закрепить', { pinned: true })
    await expect(rows.first()).toHaveAttribute('data-testid', rowId)
    await expect(page).toHaveURL(groupURL)
    await expect(field(page, 'Сообщение')).toHaveValue('Черновик группы')
    await row.click({ button: 'right' })
    await change('Отключить уведомления', { muted: true })
    await expect(row).toHaveAccessibleName(/Уведомления отключены/)
    await expect(field(page, 'Сообщение')).toHaveValue('Черновик группы')

    await page.reload()
    await expect(rows.first()).toHaveAttribute('data-testid', rowId)
    await row.click({ button: 'right' })
    await change('Открепить', { pinned: false })
    await expect(rows.nth(1)).toHaveAttribute('data-testid', rowId)

    const requests: string[] = []
    page.on('request', request => {
      const path = new URL(request.url()).pathname
      if (path === '/v1' + direct + '/messages' || path === '/v1' + direct + '/read') requests.push(path)
    })
    await vera.goto(direct)
    await field(vera, 'Сообщение').fill('До завтра')
    await button(vera, 'Отправить').click()
    await expectOneBubble(vera, 'Вы', 'До завтра')
    await page.bringToFront()
    await expect(row).toHaveAccessibleName(/Непрочитанных: 1.*До завтра/)
    await field(page, 'Сообщение').fill('Другой черновик')
    await row.click({ delay: 700 })
    await change('Включить уведомления', { muted: false })
    await expect(row).toHaveAccessibleName(/Непрочитанных: 1/)
    await row.press('Shift+F10')
    await change('В архив', { archived: true })
    await expect(row).toHaveCount(0)
    await button(page, 'Архив').click()
    await expect(row).toHaveAccessibleName(/Непрочитанных: 1/)
    await row.click({ button: 'right' })
    await expect(button(page, 'Закрепить')).toHaveCount(0)
    await change('Вернуть из архива', { archived: false })
    await expect(row).toHaveCount(0)
    await button(page, 'К чатам').click()
    await expect(row).toHaveAccessibleName(/Непрочитанных: 1/)
    await expect(page).toHaveURL(groupURL)
    await expect(field(page, 'Сообщение')).toHaveValue('Другой черновик')
    expect(requests).toEqual([])
    await row.click()
    await expect(page).toHaveURL(new URL(direct, groupURL).href)
    await expectOneBubble(page, 'Вера', 'До завтра')
    await expect(row).not.toHaveAccessibleName(/Непрочитанных/)
  } finally { await peer.close() }
})
