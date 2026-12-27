import { randomBytes } from 'node:crypto'
import { chromium, expect, test } from '@playwright/test'
import { button, createGroup, field, invite, join, register } from './chat'
import { invitePair } from './invites'
import { observeNotifications } from './pushObservation'

// Opt in only on an isolated HTTPS stack with its own VAPID key. Unlike the
// default tests this registers a real browser and sends through its provider.
test('Доставка трёх видов Web Push в Chrome без вкладок SimpleChat', async ({ browserName, browser, baseURL }) => {
  test.skip(process.env.SIMPLECHAT_WEB_PUSH_LIVE_TEST !== '1' || browserName !== 'chromium',
    'Нужен отдельный стенд Web Push и установленный Chrome')
  test.setTimeout(300_000)
  const origin = new URL(baseURL!).origin
  const local = new URL(origin).hostname === 'localhost'
  const context = await chromium.launchPersistentContext('', {
    channel: 'chrome', headless: true, baseURL, ignoreHTTPSErrors: local, serviceWorkers: 'allow',
    args: local ? ['--ignore-certificate-errors'] : [],
    ignoreDefaultArgs: ['--disable-background-networking'],
  })
  const options = { baseURL, ignoreHTTPSErrors: local, serviceWorkers: 'block' as const }
  try {
    await context.grantPermissions(['notifications'], { origin })
    const [a, b] = invitePair('WA', 'WB')
    const [c] = invitePair('WC', 'WD')
    const id = randomBytes(5).toString('hex')
    const password = randomBytes(24).toString('base64url')
    const owner = await browser.newPage(options)
    const guest = await browser.newPage(options)
    const reader = await context.newPage()
    await register(owner, a, 'owner_' + id, 'Организатор')
    await register(guest, c, 'guest_' + id, 'Участник')
    await register(reader, b, 'reader_' + id, 'Читатель', password)
    const group = await createGroup(owner, 'Проверка уведомлений')
    await invite(owner, 'reader_' + id)
    await join(reader, group, 'Проверка уведомлений')
    await button(owner, 'Закрыть').click()
    await invite(owner, 'guest_' + id)
    await reader.goto('/chats')
    await button(reader, 'Настройки').click()
    await button(reader, 'Уведомления').click()
    await expect(reader.getByRole('status')).toContainText('Получайте сообщения', { timeout: 25_000 })
    await button(reader, 'Включить уведомления').click()
    await expect(button(reader, 'Отключить уведомления')).toBeVisible({ timeout: 125_000 })
    await reader.getByRole('switch', { name: 'Показывать превью' }).click()
    await expect(reader.getByRole('switch', { name: 'Показывать превью' })).toBeChecked()
    const worker = context.serviceWorkers().find(entry => entry.url().endsWith('/sw.js'))!
    // Keep the OS listing check as the default. A separate run may check
    // only successful delivery to the browser on a headless build machine.
    const submission = process.env.SIMPLECHAT_WEB_PUSH_CHECK_SUBMISSION === '1'
    if (submission) {
      console.log('Checking successful showNotification calls only')
      await observeNotifications(worker)
    }
    await reader.close()
    expect(context.pages().some(p => p.url().startsWith(origin))).toBe(false)

    const received = async (kind: string, text?: string) => {
      await expect.poll(() => worker.evaluate(async ({ text, submission }) => {
        const scope = self as unknown as { registration: ServiceWorkerRegistration }
        const entries: Notification[] = submission
          ? Reflect.get(self, 'submitted') : await scope.registration.getNotifications()
        return entries.map(n => ({
          kind: n.data?.kind ?? 'unknown',
          preview: !text || n.body.includes(text),
        }))
      }, { text, submission }), { timeout: 45_000 }).toContainEqual({ kind, preview: true })
    }
    await join(guest, group, 'Проверка уведомлений')
    await received('membership', 'Участник')
    await field(guest, 'Сообщение').fill('Контрольное сообщение')
    await button(guest, 'Отправить').click()
    await received('message', 'Контрольное сообщение')

    const second = await browser.newPage(options)
    await second.goto('/')
    await field(second, 'Логин').fill('login_reader_' + id)
    try { await field(second, 'Пароль').fill(password) }
    catch { throw new Error('Не удалось заполнить пароль') }
    await button(second, 'Войти').click()
    await expect(button(second, 'Настройки')).toBeVisible()
    await received('security')
    const reopened = await context.newPage()
    await reopened.goto('/chats')
    await button(reopened, 'Настройки').click()
    await button(reopened, 'Уведомления').click()
    await button(reopened, 'Отключить уведомления').click()
    await expect(button(reopened, 'Включить уведомления')).toBeVisible()
    await Promise.all([owner.close(), guest.close(), second.close()])
  } finally { await context.close() }
})
