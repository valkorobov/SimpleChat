import { createECDH, randomBytes, randomUUID } from 'node:crypto'
import { expect, test, type BrowserContext, type Page, type Route, type Worker } from '@playwright/test'
import { button, createGroup, invite, join, register } from './chat'
import { invitePair } from './invites'
import type { WebEvents } from '../src/api/webPush'

test.use({
  serviceWorkers: 'allow',
  // Chromium downloads worker scripts outside the context's ignoreHTTPSErrors.
  launchOptions: async ({ browserName }, use) => {
    const url = new URL(process.env.SIMPLECHAT_BASE_URL ?? 'https://localhost:8443')
    await use(browserName === 'chromium' && url.hostname === 'localhost'
      ? { args: ['--ignore-certificate-errors'] } : {})
  },
})

test('Манифест и обработчик Web Push доступны без подмены на HTML', async ({ request }) => {
  const script = await request.get('/sw.js')
  expect(script.status()).toBe(200)
  expect(script.headers()['content-type']).toContain('javascript')
  expect(script.headers()['cache-control']).toContain('no-cache')
  expect(await script.text()).toContain('notificationclick')
  const manifest = await request.get('/manifest.webmanifest')
  expect(manifest.headers()['content-type']).toContain('application/manifest+json')
  const app = await manifest.json()
  expect(app.display).toBe('standalone')
  expect(app.id).toBeTruthy()
  for (const { src } of app.icons) expect((await request.get(src)).headers()['content-type']).toBe('image/png')
  expect((await request.get('/icons/missing.png')).status()).toBe(404)
})

// Exercise the exported service worker, real chat API and session handling
// without registering test identities with a public push service.
async function install(context: BrowserContext, deny = false, categories = false) {
  const key = createECDH('prime256v1').generateKeys().toString('base64url')
  const auth = randomBytes(16).toString('base64url')
  await context.addInitScript(({ deny, key, auth }) => {
    const permission = () => localStorage.getItem('mock-permission') ?? 'default'
    Object.defineProperty(Notification, 'permission', { get: permission })
    const subscription = () => ({
      endpoint: 'https://fcm.googleapis.com/fcm/send/qa',
      options: { applicationServerKey: Uint8Array.from(atob(key.replace(/-/g, '+').replace(/_/g, '/')),
        ch => ch.charCodeAt(0)).buffer },
      toJSON: () => ({ keys: { auth, p256dh: key } }),
      unsubscribe: async () => { localStorage.removeItem('mock-sub'); return true },
    })
    Object.defineProperties(PushManager.prototype, {
      subscribe: { value: async (options: PushSubscriptionOptionsInit) => {
        if (!options.userVisibleOnly || !options.applicationServerKey) throw new Error('Invalid options')
        localStorage.setItem('mock-permission', deny ? 'denied' : 'granted')
        if (deny) throw new DOMException('Denied', 'NotAllowedError')
        localStorage.setItem('mock-sub', '1')
        return subscription()
      }},
      getSubscription: { value: async () => localStorage.getItem('mock-sub') ? subscription() : null },
    })
  }, { deny, key, auth })

  const id = randomUUID()
  const status = {
    available: true, revision: 'initial', vapid: { key_id: 'qa', public_key: key },
    ...(categories ? { supports_events: true, incoming_call_available: true } : {}),
    binding: null as null | { binding_id: string; key_id: string; mode: 'hidden' | 'full'; events?: WebEvents },
  }
  const changes: string[] = []
  await context.route('**/v1/notifications/web', async route => {
    const req = route.request()
    if (req.method() === 'GET') return route.fulfill({ json: status })
    if (req.headers()['x-binding-revision'] !== status.revision) {
      return route.fulfill({ status: 409, json: { code: 'binding_conflict' } })
    }
    expect(req.headers()['x-csrf-protection']).toBe('1')
    status.revision = randomUUID()
    if (req.method() === 'DELETE') {
      status.binding = null
      changes.push('off')
      return route.fulfill({ status: 204 })
    }
    const body = req.postDataJSON()
    expect(body.subscription.keys.auth).toBe(auth)
    expect(body.key_id).toBe('qa')
    if (!categories) expect(body.events).toBeUndefined()
    status.binding = { binding_id: id, key_id: 'qa', mode: body.mode, events: body.events }
    changes.push(body.mode)
    return route.fulfill({ json: status })
  })
  return { status, changes, id }
}

async function settings(page: Page) {
  await button(page, 'Настройки').click()
  await button(page, 'Уведомления').click()
}

type NotificationView = { title: string; body: string; data: Record<string, unknown> | null; tag?: string }

function push(worker: Worker, payload: object) {
  return worker.evaluate(async payload => {
    let shown: NotificationView | undefined, done: Promise<void> | undefined
    const scope = self as unknown as { registration: ServiceWorkerRegistration }
    scope.registration.showNotification = async (title, options) => {
      shown = { title, body: options?.body ?? '', data: options?.data, tag: options?.tag }
    }
    const event = Object.assign(new Event('push'), {
      data: { json: () => payload }, waitUntil: (promise: Promise<void>) => { done = promise },
    })
    self.dispatchEvent(event)
    await done
    if (!shown) throw new Error('Уведомление не показано')
    return shown
  }, payload)
}

function click(worker: Worker, notification: NotificationView) {
  return worker.evaluate(async item => {
    let done: Promise<void> | undefined
    // A synthetic click cannot obtain native transient activation in Chromium.
    const windows = (self as unknown as { WindowClient: { prototype: { focus(): Promise<unknown> } } }).WindowClient
    windows.prototype.focus = async function () { return this }
    self.dispatchEvent(Object.assign(new Event('notificationclick'), {
      notification: { ...item, close() {} }, waitUntil: (promise: Promise<void>) => { done = promise },
    }))
    await done
  }, notification)
}

test('Групповой звонок доступен из панели, Web Push открывает только актуальный просмотр', async ({
  page, context, browser, browserName, baseURL,
}) => {
  test.skip(process.env.SIMPLECHAT_E2E_GROUP_CALLS !== '1' || browserName !== 'chromium', 'Нужны LiveKit и Service Worker')
  test.setTimeout(120000)
  const { id, status } = await install(context)
  const [a, b] = invitePair('GPA', 'GPB')
  const [c] = invitePair('GPC', 'GPD')
  const suffix = randomBytes(5).toString('hex')
  const account = 'peer_' + suffix
  const other = 'friend_' + suffix
  const host = await browser.newPage({ baseURL, ignoreHTTPSErrors: true })
  const peer = await browser.newPage({ baseURL, ignoreHTTPSErrors: true, viewport: { width: 390, height: 750 } })
  try {
    await Promise.all([register(host, a, 'owner_' + suffix, 'Алиса'), register(page, b, account, 'Борис'),
      register(peer, c, other, 'Лена')])
    await settings(page)
    await button(page, 'Включить уведомления').click()
    await expect(button(page, 'Отключить уведомления')).toBeVisible()
    const worker = context.serviceWorkers().find(entry => entry.url().endsWith('/sw.js'))!
    await page.goto('/chats')
    const url = await createGroup(host, 'Друзья')
    for (const [member, username] of [[page, account], [peer, other]] as const) {
      await invite(host, username)
      await join(member, url, 'Друзья')
      await host.bringToFront()
      await button(host, 'Закрыть').click()
      await expect(host.getByRole('dialog')).toHaveCount(0)
    }
    await button(host, 'Позвонить').click()
    await button(host, 'Начать голосовой звонок').click()
    const [started] = await Promise.all([
      host.waitForResponse(res => new URL(res.url()).pathname.endsWith('/start') && res.request().method() === 'POST'),
      button(host, 'Начать звонок').click(),
    ])
    expect(started.ok()).toBe(true)
    const { room } = await started.json()
    expect(room.chat_id).toBe(new URL(url).pathname.split('/').at(-1))
    expect(room.access).toBe('members')
    for (const member of [peer, page]) {
      await member.bringToFront()
      await expect(member.getByText('Идёт звонок')).toBeVisible()
      await button(member, 'Присоединиться').click()
      const preview = member.getByRole('dialog', { name: 'Групповой звонок' })
      await expect(preview.getByRole('button', { name: 'Запросить вход' })).toHaveCount(0)
      await preview.getByRole('button', { name: 'Присоединиться' }).click()
      await expect(member.getByTestId('room-gallery')).toBeVisible()
    }
    for (const member of [host, peer, page]) {
      await expect(member.getByTestId('room-gallery').getByRole('button', { name: /^Закрепить / })).toHaveCount(3)
    }
    const lobby = page.getByRole('dialog', { name: 'Групповой звонок' })
    const [left] = await Promise.all([
      page.waitForResponse(res => new URL(res.url()).pathname.endsWith('/leave')),
      button(page, 'Выйти из звонка').click(),
    ])
    expect(left.ok()).toBe(true)
    const notification = await push(worker, {
      v: 1, job_id: randomUUID(), binding_id: id, kind: 'room', room_id: room.id, revision: status.revision,
    })
    expect(notification.body).toBe('Приглашение в групповой звонок')
    await click(worker, notification)
    await expect(lobby.getByRole('button', { name: 'Присоединиться' })).toBeVisible()
    await expect(page.getByTestId('room-gallery')).toHaveCount(0)
    await lobby.getByRole('button', { name: 'Закрыть', exact: true }).click()
    await button(host, 'Участники и приглашения').click()
    await button(host, 'Завершить для всех').click()
    await button(host, 'Завершить для всех').click()
    await expect(page.getByText('Идёт звонок')).toHaveCount(0)
    await click(worker, notification)
    await expect(lobby.getByText('Звонок недоступен.')).toBeVisible()
    await expect(page.getByTestId('room-gallery')).toHaveCount(0)
  } finally { await Promise.all([host.close(), peer.close()]) }
})

test('Новая сессия проверяет доступность Web Push без автоматической подписки', async ({ page, browserName }) => {
  test.skip(browserName !== 'chromium', 'Нужны браузерные Push API')
  const [code] = invitePair('WE', 'WF')
  await page.addInitScript(() => {
    // Headless Chromium can start with permission already denied.
    Object.defineProperty(Notification, 'permission', { get: () => 'default' })
    const unexpected = () => {
      sessionStorage.setItem('permission-requested', 'yes')
      throw new Error('Unexpected permission request')
    }
    Notification.requestPermission = unexpected
    PushManager.prototype.subscribe = unexpected
  })
  const status = page.waitForResponse(response => response.url().endsWith('/v1/notifications/web')
    && response.request().method() === 'GET')
  await register(page, code, 'fresh_' + randomBytes(6).toString('hex'), 'Мария')
  const response = await status
  expect(response.status()).toBe(200)
  const state = await response.json()
  expect(state).toMatchObject({ binding: null, revision: 'initial' })
  expect(state.supports_events).toBe(true)
  expect(typeof state.incoming_call_available).toBe('boolean')
  if (process.env.SIMPLECHAT_E2E_WEB_CALL_PUSH === '0') {
    expect(state).toMatchObject({ available: true, incoming_call_available: false })
  }
  await settings(page)
  if (state.available) {
    await expect(button(page, 'Включить уведомления')).toBeVisible()
    const calls = page.getByRole('switch', { name: 'Входящие звонки' })
    if (state.incoming_call_available) {
      await expect(calls).toBeEnabled()
      await expect(calls).not.toBeChecked()
    } else await expect(calls).toHaveCount(0)
  } else {
    expect(state.vapid).toBeNull()
    await expect(page.getByRole('status')).toContainText('недоступны на этом сервере')
    await expect(button(page, 'Включить уведомления')).toHaveCount(0)
  }
  await expect(button(page, 'Журнал безопасности')).toBeVisible()
  expect(await page.evaluate(() => sessionStorage.getItem('permission-requested'))).toBeNull()
})

test('Только звонки, опоздавший вызов и отключение при потере сети', async ({ page, context, browserName }) => {
  test.skip(browserName !== 'chromium', 'Нужен доступ к Service Worker')
  const { status, changes, id } = await install(context, false, true)
  const [code] = invitePair('CA', 'CB')
  await register(page, code, 'ring_' + randomBytes(5).toString('hex'), 'Мира')
  await settings(page)
  const toggle = (name: string) => page.getByRole('switch', { name, exact: true })
  const calls = toggle('Входящие звонки')
  await expect(calls).not.toBeChecked()
  await calls.press('Space')
  for (const kind of ['Сообщения', 'Изменения состава групп', 'События безопасности']) await toggle(kind).click()
  expect(changes).toEqual([])
  await button(page, 'Включить уведомления').click()
  await expect(button(page, 'Отключить уведомления')).toBeVisible()
  expect(status.binding?.events).toEqual({ incoming_call: true, message: false, membership: false, security: false })
  const worker = context.serviceWorkers().find(entry => entry.url().endsWith('/sw.js'))!
  const payload = {
    v: 1, job_id: randomUUID(), binding_id: id, revision: status.revision, kind: 'incoming_call',
    call_id: randomUUID(), requested_media: 'video', expires_at: new Date(Date.now() + 29_000).toISOString(),
    title: 'Входящий видеозвонок', body: 'Борис',
  }
  const item = await push(worker, payload)
  expect(item.body).toBe('Входящий видеозвонок')
  expect(item.data).not.toHaveProperty('body')
  const forbidden: string[] = []
  page.on('request', request => {
    if (request.method() === 'POST' && request.url().includes('/calls')) forbidden.push(request.method())
  })
  if (process.env.SIMPLECHAT_E2E_CALLS === '1') {
    const missing = page.waitForResponse(r => r.url().endsWith('/calls/' + payload.call_id))
    await click(worker, item)
    expect((await missing).status()).toBe(200)
  } else {
    await click(worker, { ...item, data: { ...item.data, expires_at: new Date(Date.now() - 1).toISOString() } })
  }
  await expect(page.getByRole('dialog').getByText('Вызов уже недоступен', { exact: true })).toBeVisible()
  expect(forbidden).toEqual([])
  await calls.click()
  await button(page, 'Отмена').click()
  await expect(calls).toBeChecked()
  await toggle('Сообщения').click()
  await expect(button(page, 'Отключить уведомления')).toBeVisible()
  await expect.poll(() => status.binding?.events?.message).toBe(true)
  const offline = '**/v1/notifications/web'
  const unavailable = (route: Route) => route.abort('failed')
  await context.route(offline, unavailable)
  await calls.click()
  await expect(page.getByRole('status').filter({ hasText: 'при подключении' })).toBeVisible()
  expect((await push(worker, { ...payload, revision: status.revision })).data).toBeNull()
  await context.unroute(offline, unavailable)
  await button(page, 'Повторить проверку').click()
  await expect(page.getByRole('status').filter({ hasText: 'включены для этого аккаунта' })).toBeVisible()
  await expect(calls).not.toBeChecked()
  expect(status.binding?.events?.incoming_call).toBe(false)
})

test('Включение по кнопке, превью и переход в одной вкладке, выход', async ({ page, context, browserName }) => {
  test.skip(browserName !== 'chromium', 'Playwright управляет Service Worker в Chromium')
  const { id, status, changes } = await install(context)
  const [code] = invitePair('P', 'Q')
  await register(page, code, 'push_' + randomBytes(6).toString('hex'), 'Анна')
  const created = page.waitForResponse(r => r.url().endsWith('/v1/chats/group') && r.request().method() === 'POST')
  const url = await createGroup(page, 'Поход')
  const chat = await (await created).json()
  await page.goto('/chats')
  await settings(page)
  const enable = button(page, 'Включить уведомления')
  await expect(enable).toBeVisible()
  expect(await page.evaluate(() => Notification.permission)).toBe('default')
  await enable.click()
  const toggle = page.getByRole('switch', { name: 'Показывать превью' })
  await expect(toggle).not.toBeChecked()
  expect(changes).toEqual(['hidden'])
  const worker = context.serviceWorkers().find(entry => entry.url().endsWith('/sw.js'))!
  const payload = {
    v: 1, job_id: randomUUID(), binding_id: id, kind: 'membership', chat_id: chat.chat_id,
    membership_id: chat.membership_id, revision: status.revision, title: 'Поход', body: 'Новый участник — Ирина',
  }
  const hidden = await push(worker, payload)
  expect(hidden.body).toBe('Состав группы изменился')
  expect((await push(worker, payload)).tag).toBe(hidden.tag)
  await toggle.press('Space')
  await expect(toggle).toBeChecked()
  expect((await push(worker, payload)).body).toBe(hidden.body)
  const full = await push(worker, { ...payload, revision: status.revision })
  expect(full.body).toBe(payload.body)
  expect(full.data).not.toHaveProperty('body')
  expect((await push(worker, { ...payload, binding_id: randomUUID() })).data).toBeNull()
  const other = await context.newPage()
  await other.goto('/chats')
  await expect(button(other, 'Настройки')).toBeVisible()
  await page.bringToFront()
  await click(worker, full)
  await expect.poll(() => context.pages().filter(p => p.url() === url).length).toBe(1)
  expect(changes).toEqual(['hidden', 'full'])
  await other.close()
  await page.goto('/chats')
  await settings(page)
  await button(page, 'Отключить уведомления').click()
  await expect(enable).toBeVisible()
  expect(changes).toEqual(['hidden', 'full', 'off'])
  expect((await push(worker, payload)).data).toBeNull()
  await enable.click()
  await expect(toggle).not.toBeChecked()
  await button(page, 'К настройкам').click()
  await button(page, 'Выйти из аккаунта').click()
  await expect(button(page, 'Войти')).toBeVisible()
  expect((await push(worker, payload)).data).toBeNull()
})

test('Переход в журнал сверяет доступ к событию, смена аккаунта отменяет старую цель', async ({
  page, context, browserName,
}) => {
  test.skip(browserName !== 'chromium', 'Нужен доступ к Service Worker')
  const { id, status } = await install(context)
  const [a, b] = invitePair('WA', 'WB')
  const sessionId = await register(page, a, 'journal_' + randomBytes(5).toString('hex'), 'Михаил')
  const response = await page.request.get('/v1/security/events?important=false', {
    headers: { 'X-SimpleChat-Client': 'web', 'X-Session-Id': sessionId },
  })
  expect(response.status()).toBe(200)
  const event = (await response.json()).items[0]
  await settings(page)
  await button(page, 'Включить уведомления').press('Enter')
  await expect(button(page, 'Отключить уведомления')).toBeVisible()
  const worker = context.serviceWorkers().find(entry => entry.url().endsWith('/sw.js'))!
  const payload = {
    v: 1, job_id: randomUUID(), binding_id: id, revision: status.revision,
    kind: 'security', event_id: event.id, login: false,
  }
  const item = await push(worker, payload)
  expect(item.body).toBe('Событие безопасности')
  const path = '/v1/security/events/' + event.id
  const checked = page.waitForResponse(r => r.url().endsWith(path))
  await click(worker, item)
  expect((await checked).status()).toBe(200)
  await expect(page.getByText('IP-адрес', { exact: true })).toBeVisible()
  await page.goto('/chats')
  await button(page, 'Настройки').click()
  await button(page, 'Выйти из аккаунта').click()
  await expect(button(page, 'Войти')).toBeVisible()
  status.binding = null
  status.revision = 'initial'
  await register(page, b, 'other_' + randomBytes(5).toString('hex'), 'Елена')
  await settings(page)
  await expect(button(page, 'Включить уведомления')).toBeVisible()
  const requests: string[] = []
  page.on('request', request => { if (request.url().endsWith(path)) requests.push(path) })
  await click(worker, item)
  expect((await push(worker, payload)).data).toBeNull()
  await expect(button(page, 'Включить уведомления')).toBeVisible()
  expect(requests).toEqual([])
})

test('Отказ в разрешении сохраняет доступ к журналу без регистрации', async ({ page, context, browserName }) => {
  test.skip(browserName !== 'chromium', 'Подмена PushManager в Chromium')
  const { changes } = await install(context, true)
  const [code] = invitePair('R', 'S')
  await register(page, code, 'deny_' + randomBytes(6).toString('hex'), 'Борис')
  await settings(page)
  await button(page, 'Включить уведомления').click()
  await expect(page.getByText(/^Уведомления заблокированы/)).toBeVisible()
  await expect(button(page, 'Журнал безопасности')).toBeVisible()
  expect(changes).toEqual([])
})

test('Отключение в другой вкладке опережает задержанную регистрацию', async ({ page, context, browserName }) => {
  test.skip(browserName !== 'chromium', 'Подмена PushManager в Chromium')
  const { changes } = await install(context)
  const [code] = invitePair('P', 'Q')
  await register(page, code, 'late_' + randomBytes(6).toString('hex'), 'Вера')
  await settings(page)
  const other = await context.newPage()
  await other.goto('/chats')
  await settings(other)
  await expect(button(other, 'Включить уведомления')).toBeVisible()
  let release!: () => void
  const hold = new Promise<void>(resolve => { release = resolve })
  await context.route('**/v1/notifications/web', async route => {
    if (route.request().method() === 'PUT') await hold
    await route.fallback()
  })
  const sent = page.waitForRequest(r => r.url().endsWith('/notifications/web') && r.method() === 'PUT')
  await button(page, 'Включить уведомления').click()
  await sent
  try {
    await button(other, 'Отключить уведомления').click()
    await expect(button(other, 'Включить уведомления')).toBeVisible()
  } finally { release() }
  await expect(button(page, 'Включить уведомления')).toBeVisible()
  expect(changes).toEqual(['off'])
})

test('Закрытые вкладки, запуск клиента из уведомления и однократное открытие', async ({ page, context, browserName }) => {
  test.skip(browserName !== 'chromium', 'В Chromium доступна проверка Service Worker без вкладки')
  const { id, status } = await install(context)
  const [code] = invitePair('P', 'Q')
  await register(page, code, 'cold_' + randomBytes(6).toString('hex'), 'Ирина')
  const created = page.waitForResponse(r => r.url().endsWith('/v1/chats/group') && r.request().method() === 'POST')
  const url = await createGroup(page, 'Кино')
  const chat = await (await created).json()
  await settings(page)
  await button(page, 'Включить уведомления').click()
  await expect(button(page, 'Отключить уведомления')).toBeVisible()
  const worker = context.serviceWorkers().find(entry => entry.url().endsWith('/sw.js'))!
  await page.close()
  const item = await push(worker, {
    v: 1, job_id: randomUUID(), binding_id: id, revision: status.revision,
    kind: 'message', chat_id: chat.chat_id, membership_id: chat.membership_id,
  })
  expect(item.body).toBe('Новое сообщение')
  // Let Playwright perform the window creation a trusted click would allow.
  // Delay returning the window to the worker until Gate has already mounted.
  await worker.evaluate(() => {
    const scope = self as unknown as {
      requested?: string; resolve?: () => void
      clients: { openWindow?(url: string): Promise<unknown>; matchAll(options: object): Promise<unknown[]> }
    }
    scope.clients.openWindow = async url => {
      scope.requested = url
      await new Promise<void>(resolve => { scope.resolve = resolve })
      return (await scope.clients.matchAll({ type: 'window', includeUncontrolled: true }))[0]
    }
  })
  const opening = click(worker, item)
  await expect.poll(() => worker.evaluate(() => Reflect.get(self, 'requested'))).toBe('/chats')
  const target = await context.newPage()
  await target.goto('/chats')
  await expect(button(target, 'Настройки')).toBeVisible()
  await worker.evaluate(() => Reflect.get(self, 'resolve')())
  await opening
  await expect(target).toHaveURL(url)
  await target.goto('/chats')
  await expect(button(target, 'Настройки')).toBeVisible()
  expect(await worker.evaluate(() => new Promise<boolean>((resolve, reject) => {
    const db = indexedDB.open('simplechat.push.v1')
    db.onerror = reject
    db.onsuccess = () => {
      const read = db.result.transaction('state').objectStore('state').get('click')
      read.onsuccess = () => resolve(!!read.result)
      db.result.close()
    }
  }))).toBe(false)
})
