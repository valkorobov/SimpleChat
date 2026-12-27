import { randomBytes } from 'node:crypto'
import { chromium, expect, test } from '@playwright/test'
import { button, field, find, register } from './chat'
import { invitePair } from './invites'
import { observeNotifications } from './pushObservation'

const devices = ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream']
test.use({ launchOptions: { args: devices } })

// Explicit live test for a disposable HTTPS deployment. Use a fresh Chrome
// profile so no developer account, existing subscription or real media is used.
for (const video of [false, true]) {
  const title = video ? 'Видеозвонок с превью' : 'Аудиозвонок со скрытым именем'
  test(title + ' через внешний Web Push без вкладок SimpleChat', async ({ browserName, page, baseURL }) => {
    test.skip(video && process.env.SIMPLECHAT_E2E_VIDEO_CALLS !== '1', 'Нужны видеозвонки')
    test.skip(process.env.SIMPLECHAT_WEB_PUSH_LIVE_TEST !== '1' || process.env.SIMPLECHAT_E2E_CALLS !== '1' ||
      browserName !== 'chromium', 'Нужны Chrome, тестовые ключи VAPID и стенд с фоновыми звонками')
    test.setTimeout(240_000)
    const origin = new URL(baseURL!).origin
    const local = new URL(origin).hostname === 'localhost'
    const context = await chromium.launchPersistentContext('', {
      channel: 'chrome', headless: true, baseURL, ignoreHTTPSErrors: local, serviceWorkers: 'allow',
      args: [...devices, ...(local ? ['--ignore-certificate-errors'] : [])],
      ignoreDefaultArgs: ['--disable-background-networking'],
    })
    try {
      await context.grantPermissions(['notifications', 'microphone'], { origin })
      const [a, b] = invitePair('CA', 'CB')
      const suffix = randomBytes(5).toString('hex')
      const name = 'receiver_' + suffix
      const receiver = await context.newPage()
      await register(page, a, 'caller_' + suffix, 'Алиса')
      await register(receiver, b, name, 'Борис')
      await button(page, 'Новый чат').click()
      await find(page, name)
      await button(page, 'Открыть чат').click()
      await field(page, 'Сообщение').fill('Созвонимся?')
      await button(page, 'Отправить').click()
      await expect(button(page, 'Позвонить')).toBeVisible()

      await button(receiver, 'Настройки').click()
      await button(receiver, 'Уведомления').click()
      const toggle = (name: string) => receiver.getByRole('switch', { name, exact: true })
      await expect(toggle('Входящие звонки')).toBeEnabled({ timeout: 20_000 })
      await expect(toggle('Входящие звонки')).not.toBeChecked()
      for (const category of ['Входящие звонки', 'Сообщения', 'Изменения состава групп', 'События безопасности']) {
        await toggle(category).click()
      }
      const saved = receiver.waitForResponse(r => r.url().endsWith('/notifications/web') &&
        r.request().method() === 'PUT', { timeout: 125_000 })
      await button(receiver, 'Включить уведомления').click()
      const registration = await saved
      expect(registration.status()).toBe(200)
      expect((await registration.json()).binding.events).toEqual({
        incoming_call: true, message: false, membership: false, security: false,
      })
      await expect(button(receiver, 'Отключить уведомления')).toBeVisible()
      const worker = context.serviceWorkers().find(entry => entry.url().endsWith('/sw.js'))!

      // First confirm that a rendered invitation in this browser reaches the
      // server. Reading a call in the background is not a presentation receipt.
      await receiver.goto('/chats')
      await receiver.bringToFront()
      await expect(button(receiver, 'Новый чат')).toBeVisible()
      const presented = receiver.waitForResponse(r => r.url().endsWith('/presented'), { timeout: 10_000 })
      await button(page, 'Позвонить').click()
      expect((await presented).status()).toBe(204)
      await button(receiver, 'Отклонить').click()
      await expect(button(page, 'Завершить звонок')).toHaveCount(0)
      if (video) {
        await button(receiver, 'Настройки').click()
        await button(receiver, 'Уведомления').click()
        const updated = receiver.waitForResponse(r => r.url().endsWith('/notifications/web') &&
          r.request().method() === 'PUT')
        await toggle('Показывать превью').click()
        expect((await (await updated).json()).binding.mode).toBe('full')
        await expect(toggle('Показывать превью')).toBeChecked()
      }
      await receiver.close()
      await observeNotifications(worker)
      expect(context.pages().some(p => p.url().startsWith(origin))).toBe(false)
      const created = page.waitForResponse(r => r.url().endsWith('/v1/calls') && r.request().method() === 'POST')
      await button(page, video ? 'Видеозвонок' : 'Позвонить').click()
      const id = (await (await created).json()).call.call_id as string
      await expect.poll(() => worker.evaluate(({ id, video }) => {
        const entries = Reflect.get(self, 'submitted') as Notification[]
        return entries.map(entry => ({
          current: entry.data?.kind === 'incoming_call' && entry.data.call_id === id,
          title: entry.title === (video ? 'Входящий видеозвонок' : 'SimpleChat'),
          preview: entry.body === (video ? 'Алиса' : 'Входящий аудиозвонок'),
        }))
      }, { id, video }), { timeout: 23_000, intervals: [100, 200, 300] })
        .toEqual([{ current: true, title: true, preview: true }])

      // A trusted operating-system click cannot be generated in Playwright.
      // Use the actual card when available or the submitted notification data.
      const opening = worker.evaluate(async id => {
        const scope = self as unknown as {
          registration: ServiceWorkerRegistration
          clients: { openWindow(url: string): Promise<unknown>; matchAll(options: object): Promise<unknown[]> }
          requested?: string; release?: () => void
        }
        const entries = await scope.registration.getNotifications()
        const card = entries.find(n => n.data?.call_id === id)
        const notification = card ?? { data: Reflect.get(self, 'submitted')[0].data, close() {} }
        scope.clients.openWindow = async url => {
          scope.requested = url
          await new Promise<void>(resolve => { scope.release = resolve })
          return (await scope.clients.matchAll({ type: 'window', includeUncontrolled: true }))[0]
        }
        let pending: Promise<void> | undefined
        self.dispatchEvent(Object.assign(new Event('notificationclick'), {
          notification, waitUntil(task: Promise<void>) { pending = task },
        }))
        await pending
        return !!card
      }, id)
      await expect.poll(() => worker.evaluate(() => Reflect.get(self, 'requested'))).toBe('/chats')
      const target = await context.newPage()
      const check = target.waitForResponse(r => r.url().endsWith('/calls/' + id), { timeout: 12_000 })
      await target.goto('/chats')
      await worker.evaluate(() => Reflect.get(self, 'release')())
      const retained = await opening
      test.info().annotations.push({ type: 'getNotifications', description: retained ? 'listed' : 'not listed' })
      console.log('Chrome getNotifications:', retained ? 'listed' : 'not listed')
      expect((await check).status()).toBe(200)
      await button(target, video ? 'Ответить голосом' : 'Принять').click()
      for (const client of [page, target]) {
        await expect(button(client, 'Выключить микрофон')).toBeVisible({ timeout: 15_000 })
      }
      await button(page, 'Завершить звонок').click()
      await expect(button(target, 'Завершить звонок')).toHaveCount(0)
      await button(target, 'Настройки').click()
      await button(target, 'Уведомления').click()
      await target.getByRole('switch', { name: 'Входящие звонки' }).click()
      await button(target, 'Отключить все уведомления').click()
      await expect(button(target, 'Включить уведомления')).toBeVisible()
    } finally { await context.close() }
  })
}
