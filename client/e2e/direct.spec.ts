import { randomBytes } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { button, expectOneBubble, field, register } from './chat'
import { invitePair } from './invites'

const unread = (page: Page, count: number) => page.getByLabel('Непрочитанных: ' + count, { exact: true })
const badges = (page: Page) => page.getByLabel(/^Непрочитанных: /)

function trackReads(page: Page, path: string) {
  const reads: string[] = []
  page.on('request', request => {
    if (request.method() === 'PUT' && new URL(request.url()).pathname === path) {
      reads.push(request.postDataJSON().last_read_seq)
    }
  })
  return reads
}

async function expectRead(page: Page, path: string, seq: string) {
  const response = await page.waitForResponse(res => new URL(res.url()).pathname === path
    && res.request().method() === 'PUT' && res.request().postDataJSON().last_read_seq === seq,
  { timeout: 10_000 })
  expect(response.status()).toBe(200)
  expect(await response.json()).toMatchObject({
    membership_id: response.request().postDataJSON().membership_id,
    last_read_seq: seq, last_event_seq: seq, unread_count: 0,
  })
}

async function expectDelta(
  page: Page, path: string, after: string, seq: string, text: string, latest = seq,
) {
  const response = await page.waitForResponse(res => {
    const url = new URL(res.url())
    return res.request().method() === 'GET' && url.pathname === path
      && url.searchParams.get('after') === after
  }, { timeout: 10_000 })
  expect(response.status()).toBe(200)
  const delta = await response.json()
  expect(delta).toMatchObject({
    membership_id: expect.any(String), next_after: seq, last_event_seq: latest, has_more: seq !== latest,
    events: [{ seq, kind: 'message.created', entity_id: expect.any(String) }],
    messages: [{ created_seq: seq, text }],
  })
  expect(delta.messages[0].message_id).toBe(delta.events[0].entity_id)
}

// Observe server frames only. Never record the client's initial ticket frame.
function observeEvents(page: Page) {
  const hints = new Set<string>()
  page.on('websocket', socket => {
    if (new URL(socket.url()).pathname !== '/v1/events') return
    socket.on('framereceived', ({ payload }) => {
      const frame = JSON.parse(payload.toString())
      if (frame.v !== 1) return
      if (frame.type === 'ready') hints.add('ready')
      if (frame.type === 'user.changed') hints.add('user.changed')
      if (frame.type === 'chat.changed') hints.add(`${frame.chat_id}:${frame.last_event_seq}`)
    })
  })
  return (key: string) => expect.poll(() => hints.has(key), { message: 'Ожидание события WSS' }).toBe(true)
}

test('Доставка без дублей и синхронизация прочтения в двух вкладках', async ({
  browser, baseURL,
}) => {
  const [codeA, codeB] = invitePair('A', 'B')
  const suffix = randomBytes(6).toString('hex')
  const options = { baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' as const }
  const mobile = await browser.newContext({ ...options, viewport: { width: 390, height: 844 } })
  const desktop = await browser.newContext({ ...options, viewport: { width: 1440, height: 900 } })
  try {
    const [alice, boris] = await Promise.all([mobile.newPage(), desktop.newPage()])
    const aliceEvent = observeEvents(alice)
    const borisEvent = observeEvents(boris)
    await Promise.all([
      register(alice, codeA, 'alice_' + suffix, 'Алиса'),
      register(boris, codeB, 'boris_' + suffix, 'Борис'),
    ])
    await Promise.all([aliceEvent('ready'), borisEvent('ready')])

    await button(alice, 'Новый чат').click()
    await field(alice, 'Поиск по имени').fill('@boris_' + suffix)
    await button(alice, 'Найти').click()
    await button(alice, 'Открыть чат').click()
    await expect(alice).toHaveURL(/\/chats\/[0-9a-f-]{36}$/)
    const chatPath = new URL(alice.url()).pathname
    const id = chatPath.split('/').at(-1)
    await expect(button(alice, 'К чатам')).toBeVisible()
    await expect(button(alice, 'Новый чат')).toBeHidden()

    const message = 'Привет из мобильного браузера'
    const endpoint = '/v1' + chatPath + '/messages'
    const eventsPath = '/v1' + chatPath + '/events'
    const readPath = '/v1' + chatPath + '/read'
    let committedStatus: number | undefined
    await alice.route(url => url.pathname === endpoint, async route => {
      if (route.request().method() !== 'POST' || committedStatus !== undefined) {
        return route.continue()
      }
      // Forward the unmodified command to PostgreSQL via the actual API. Lose only the ACK.
      const response = await route.fetch({ maxRedirects: 0 })
      committedStatus = response.status()
      await route.abort('connectionreset')
    })
    await field(alice, 'Сообщение').fill(message)
    await Promise.all([
      alice.waitForEvent('requestfailed', request =>
        request.method() === 'POST' && new URL(request.url()).pathname === endpoint),
      button(alice, 'Отправить').click(),
    ])
    expect(committedStatus).toBe(201)
    await borisEvent(id + ':1')
    await expectOneBubble(alice, 'Вы', message)
    const sent = alice.getByTestId('message-history').getByLabel(/^Вы, Привет из мобильного браузера,/)
    await expect(sent).toHaveAttribute('aria-label', /, Отправлено$/)
    await expect(unread(boris, 1)).toBeVisible()

    // Same cookies, separate sockets. The list-only tab must never advance the cursor.
    const list = await desktop.newPage()
    const listEvent = observeEvents(list)
    const listReads = trackReads(list, readPath)
    await list.goto('/chats')
    await listEvent('ready')
    await expect(unread(list, 1)).toBeVisible()
    await boris.bringToFront()
    await Promise.all([
      expectRead(boris, readPath, '1'),
      boris.getByText('Алиса', { exact: true }).click(),
    ])
    await expect(boris).toHaveURL(alice.url())
    await expect(button(boris, 'Новый чат')).toBeVisible()
    await expectOneBubble(boris, 'Алиса', message)
    await expect(sent).toHaveAttribute('aria-label', /, Прочитано$/)
    await listEvent('user.changed')
    for (const tab of [boris, list]) await expect(badges(tab)).toHaveCount(0)

    const reply = 'Вижу одно сообщение'
    await field(boris, 'Сообщение').fill(reply)
    await Promise.all([
      expectRead(alice, readPath, '2'),
      field(boris, 'Сообщение').press('Enter').then(() => alice.bringToFront()),
    ])
    await aliceEvent(id + ':2')
    await expectOneBubble(alice, 'Борис', reply)
    await expectOneBubble(boris, 'Вы', reply)

    // Install before reload so we can cut an established connection even when a browser
    // keeps existing sockets alive in offline mode. Forward real server frames unchanged.
    let disconnect: (() => Promise<void>) | undefined
    let readyCount = 0
    await alice.routeWebSocket(url => url.pathname === '/v1/events', client => {
      const server = client.connectToServer()
      server.onMessage(frame => {
        if (JSON.parse(frame.toString()).type === 'ready') readyCount++
        client.send(frame)
      })
      disconnect = async () => { await Promise.all([client.close(), server.close()]) }
    })
    await Promise.all([alice.reload(), boris.reload()])
    await expectOneBubble(alice, 'Вы', message)
    await expect(sent).toHaveAttribute('aria-label', /, Прочитано$/)
    await expectOneBubble(alice, 'Борис', reply)
    await expectOneBubble(boris, 'Алиса', message)
    await expectOneBubble(boris, 'Вы', reply)

    await expect.poll(() => readyCount).toBeGreaterThan(0)
    if (!disconnect) throw new Error('Нет соединения WSS для проверки разрыва')
    await mobile.setOffline(true)
    await disconnect()
    const missed = 'Пишу, пока ты без сети'
    await field(boris, 'Сообщение').fill(missed)
    await button(boris, 'Отправить').click()
    await expectOneBubble(boris, 'Вы', missed)
    await expect(alice.getByText(missed, { exact: true })).toHaveCount(0)

    const previousConnections = readyCount
    let historyFetches = 0
    alice.on('request', request => {
      if (request.method() === 'GET' && new URL(request.url()).pathname === endpoint) historyFetches++
    })
    await Promise.all([
      expectDelta(alice, eventsPath, '2', '3', missed),
      expectRead(alice, readPath, '3'),
      mobile.setOffline(false).then(() => alice.bringToFront()),
    ])
    await expect.poll(() => readyCount).toBeGreaterThan(previousConnections)
    await expectOneBubble(alice, 'Вы', message)
    await expectOneBubble(alice, 'Борис', reply)
    await expectOneBubble(alice, 'Борис', missed)
    expect(historyFetches).toBe(0)

    // Headless engines can keep all tabs visible. In that case simulate only Page Visibility.
    await list.bringToFront()
    await boris.evaluate(() => {
      if (document.visibilityState === 'hidden') return
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' })
      Object.defineProperty(document, 'hidden', { configurable: true, value: true })
      document.dispatchEvent(new Event('visibilitychange'))
    })
    const hiddenReads = trackReads(boris, readPath)
    // Exercise two real pages without having to send a hundred messages.
    const eventsUrl = (url: URL) => url.pathname === eventsPath
    await boris.route(eventsUrl, route => {
      const url = new URL(route.request().url())
      url.searchParams.set('limit', '1')
      return route.continue({ url: url.href })
    })
    for (const count of [1, 2]) {
      await field(alice, 'Сообщение').fill('Сообщение в фоне ' + count)
      await button(alice, 'Отправить').click()
      await listEvent(id + ':' + (3 + count))
      await expect(unread(list, count)).toBeVisible()
    }
    expect(hiddenReads).toEqual([])
    const background = alice.getByTestId('message-history').getByLabel(/^Вы, Сообщение в фоне 2,/)
    await expect(background).toHaveAttribute('aria-label', /, Отправлено$/)
    await Promise.all([
      expectDelta(boris, eventsPath, '3', '4', 'Сообщение в фоне 1', '5'),
      expectDelta(boris, eventsPath, '4', '5', 'Сообщение в фоне 2'),
      expectRead(boris, readPath, '5'),
      boris.bringToFront().then(() => boris.evaluate(() => {
        if (!Object.hasOwn(document, 'visibilityState')) return
        Reflect.deleteProperty(document, 'visibilityState')
        Reflect.deleteProperty(document, 'hidden')
        document.dispatchEvent(new Event('visibilitychange'))
      })),
    ])
    await boris.unroute(eventsUrl)
    await expectOneBubble(boris, 'Алиса', 'Сообщение в фоне 1')
    await expectOneBubble(boris, 'Алиса', 'Сообщение в фоне 2')
    await expect(background).toHaveAttribute('aria-label', /, Прочитано$/)
    await expect(badges(list)).toHaveCount(0)
    // Even an active tab should not read through a settings sheet.
    await button(boris, 'Настройки').click()
    await field(alice, 'Сообщение').fill(Array.from({ length: 60 }, (_, i) => 'Строка ' + i).join('\n'))
    await button(alice, 'Отправить').click()
    await expect(unread(list, 1)).toBeVisible()
    await boris.bringToFront()
    await Promise.all([
      expectRead(boris, readPath, '6'),
      button(boris, 'Закрыть').click(),
    ])
    await expect(badges(list)).toHaveCount(0)

    // Move up into history. Incoming messages below the viewport should stay unread.
    await boris.getByLabel(/^Алиса, Привет из мобильного браузера,/).scrollIntoViewIfNeeded()
    await expect(button(boris, 'К последнему сообщению')).toBeVisible()
    const scrolledReads = trackReads(boris, readPath)
    for (const count of [1, 2]) {
      await field(alice, 'Сообщение').fill('Ниже границы экрана ' + count)
      await button(alice, 'Отправить').click()
      await boris.bringToFront()
      await expect(unread(boris, count)).toBeVisible()
      await expect(button(boris, 'К новым сообщениям, ' + count)).toBeVisible()
    }
    expect(scrolledReads).toEqual([])
    await Promise.all([
      expectRead(boris, readPath, '8'),
      button(boris, 'К новым сообщениям, 2').click(),
    ])
    await expect(badges(list)).toHaveCount(0)
    await boris.reload()
    await expectOneBubble(boris, 'Алиса', 'Ниже границы экрана 2')
    await expect(badges(boris)).toHaveCount(0)
    await expect(boris.getByText('Новые сообщения', { exact: true })).toHaveCount(0)
    expect(scrolledReads).toEqual(['8'])
    expect(listReads).toEqual([])

    // Expire only the first delta that actually contains the newly committed message.
    // All history requests, including the recovery snapshot, still go to the server.
    const draft = 'Черновик до сброса курсора'
    const incoming = 'После истечения курсора'
    await field(boris, 'Сообщение').fill(draft)
    let expired = false
    await boris.route(url => eventsUrl(url) && url.searchParams.get('after') === '8', async route => {
      const response = await route.fetch({ maxRedirects: 0 })
      if (!expired && response.ok() && (await response.json()).last_event_seq === '9') {
        expired = true
        return route.fulfill({ status: 410, json: { code: 'cursor_expired' } })
      }
      return route.fulfill({ response })
    })
    await field(alice, 'Сообщение').fill(incoming)
    const [snapshot] = await Promise.all([
      boris.waitForResponse(res => expired && res.request().method() === 'GET'
        && new URL(res.url()).pathname === endpoint, { timeout: 10_000 }),
      expectRead(boris, readPath, '9'),
      button(alice, 'Отправить').click().then(() => boris.bringToFront()),
    ])
    expect(snapshot.status()).toBe(200)
    const history = await snapshot.json()
    expect(history.snapshot_seq).toBe('9')
    expect(history.items).toHaveLength(9)
    expect(history.items.slice(0, 3).map((row: { text: string }) => row.text)).toEqual([message, reply, missed])
    expect(history.items.at(-1).text).toBe(incoming)
    await expectOneBubble(boris, 'Алиса', incoming)
    await expectOneBubble(boris, 'Алиса', 'Ниже границы экрана 2')
    await expect(boris.getByTestId('message-history').getByLabel(/^(Алиса|Вы), /)).toHaveCount(9)
    await expect(field(boris, 'Сообщение')).toHaveValue(draft)
    await expect(badges(list)).toHaveCount(0)

    // Hold the panel one row above its layout position, as during a keyboard transition.
    // Both rows are inside the list. Only the penultimate one is above the panel.
    const footer = boris.getByTestId('thread-footer')
    const feed = boris.getByTestId('message-history')
    const panelReads = trackReads(boris, readPath)
    await footer.evaluate(node => { node.style.transform = 'translateY(-55px)' })
    const partial = boris.waitForResponse(res => new URL(res.url()).pathname === readPath
      && res.request().method() === 'PUT')
    for (const text of ['Видимая строка', 'За панелью']) {
      await field(alice, 'Сообщение').fill(text)
      await button(alice, 'Отправить').click()
      await boris.bringToFront()
      await expectOneBubble(boris, 'Алиса', text)
    }
    const panel = (await footer.boundingBox())!
    const hidden = (await feed.getByText('За панелью', { exact: true }).boundingBox())!
    expect(hidden.y).toBeGreaterThanOrEqual(panel.y)
    expect(hidden.y + hidden.height).toBeLessThanOrEqual(panel.y + panel.height)
    expect(await (await partial).json()).toMatchObject({
      last_read_seq: '10', last_event_seq: '11', unread_count: 1,
    })
    await expect(unread(list, 1)).toBeVisible()
    expect(panelReads).toEqual(['10'])
    const historyOfSender = alice.getByTestId('message-history')
    await expect(historyOfSender.getByLabel(/^Вы, Видимая строка,/)).toHaveAttribute('aria-label', /, Прочитано$/)
    const covered = historyOfSender.getByLabel(/^Вы, За панелью,/)
    await expect(covered).toHaveAttribute('aria-label', /, Отправлено$/)
    await Promise.all([
      expectRead(boris, readPath, '11'),
      footer.evaluate(node => { node.style.removeProperty('transform') })
        .then(() => boris.setViewportSize({ width: 1440, height: 920 })),
    ])
    await expect(badges(list)).toHaveCount(0)
    await expect(covered).toHaveAttribute('aria-label', /, Прочитано$/)
    expect(panelReads).toEqual(['10', '11'])
    expect(listReads).toEqual([])
  } finally {
    await Promise.all([mobile.close(), desktop.close()])
  }
})
