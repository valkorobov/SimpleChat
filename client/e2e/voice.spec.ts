import { randomBytes } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { expect, test, type Page } from '@playwright/test'
import type { ChatList } from '../src/api/chat'
import { button, field, find, register } from './chat'
import { invitePair } from './invites'
import { openFixture } from './fixture'

const id = (n: number) => '00000000-0000-4000-8000-' + String(n).padStart(12, '0')

async function openVoice(page: Page, enabled = true, local = false, clip?: Buffer) {
  const first = page.waitForResponse(response => new URL(response.url()).pathname === '/v1/chats')
  const notify = await openFixture(page)
  const list: ChatList = await (await first).json()
  const chat = list.items.find(row => row.chat_id === id(201))!
  const capabilities = { ...list.capabilities, voice_transcription: enabled, local_voice_transcription: local }
  const duration = clip ? await page.evaluate(async data => {
    const bytes = Uint8Array.from(atob(data), c => c.charCodeAt(0))
    return (await new OfflineAudioContext(1, 1, 16000).decodeAudioData(bytes.buffer)).duration
  }, clip.toString('base64')) : 30
  await page.route(url => url.pathname === '/v1/chats', route => route.fulfill({ json: { ...list, capabilities } }))
  const items = [false, true].map((voice, i) => ({
    kind: 'file', chat_id: chat.chat_id, sender_id: id(101), message_id: id(500 + i),
    created_seq: String(i + 7), updated_seq: String(i + 7), created_at: new Date().toISOString(),
    text: '', can_edit: false, can_delete: false, content_version: 1,
    attachment: { asset_id: id(600 + i), name: 'voice.m4a', mime: 'audio/mp4', duration,
      size: clip?.length ?? 125, has_preview: false, height: null, width: null, voice },
  }))
  await page.route('**/v1/chats/*/messages', route => route.fulfill({ json: {
    membership_id: chat.membership_id, snapshot_seq: '8', has_more: false, items,
  } }))
  await page.getByRole('button', { name: /^Максим Лебедев,/ }).click()
  await expect(button(page, 'Воспроизвести голосовое сообщение')).toBeVisible()
  return { notify, chat, capabilities, voice: items[1] }
}

test('Обычный аудиофайл и запись без разрешения на расшифровку остаются без кнопки', async ({ page }) => {
  await openVoice(page, false)
  await expect(button(page, 'Расшифровать')).toHaveCount(0)
})

test('Слабое устройство использует сервер без загрузки модели или аудио', async ({ page }) => {
  await page.addInitScript(() => Object.defineProperty(navigator, 'hardwareConcurrency', { value: 2 }))
  const events: string[] = []
  page.on('request', request => {
    if (/\/asr[/-]|\/attachment\?/.test(request.url())) events.push(request.url())
  })
  await openVoice(page, true, true)
  await page.route('**/v1/messages/*/transcription', route => {
    events.push(route.request().method())
    return route.fulfill({ json: events.length === 1 ? { state: 'absent' } : { state: 'ready', text: 'Текст сервера' } })
  })
  await button(page, 'Расшифровать').click()
  await expect(page.getByText('Текст сервера', { exact: true })).toBeVisible()
  expect(events).toEqual(['GET', 'POST'])
})

test('Кнопка запускает локальный TinyASR, повторное открытие проверяет права без нового вычисления', async ({ page }) => {
  const path = process.env.SIMPLECHAT_E2E_ASR_CLIP
  test.skip(!path, 'Requires a synthetic M4A and a web build with local TinyASR')
  const clip = readFileSync(path!)
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'hardwareConcurrency', { value: 8 })
    Object.defineProperty(navigator, 'deviceMemory', { value: 8 })
  })
  const calls: string[] = []
  const models: string[] = []
  page.on('request', request => {
    if (request.url().endsWith('/asr/model.tzf.gz')) models.push(request.method())
  })
  await openVoice(page, true, true, clip)
  await page.route('**/v1/messages/*/attachment?variant=content', route => {
    expect(route.request().headers()['x-membership-id']).toBe(id(301))
    calls.push('audio')
    return route.fulfill({ body: clip, contentType: 'audio/mp4', headers: { 'Content-Length': String(clip.length) } })
  })
  await page.route('**/v1/messages/*/transcription', route => {
    calls.push(route.request().method())
    return route.fulfill({ json: { state: 'absent' } })
  })
  const result = page.getByText('Распознано на устройстве, возможны ошибки', { exact: true })
  expect(models).toEqual([])
  await button(page, 'Расшифровать').click()
  await expect(result).toBeVisible({ timeout: 30000 })
  await button(page, 'Свернуть расшифровку').click()
  await expect(result).toHaveCount(0)
  await button(page, 'Расшифровать').click()
  await expect(result).toBeVisible()
  expect(calls).toEqual(['GET', 'audio', 'GET', 'GET'])
  expect(models).toEqual(['GET'])
})

test('Текст открывается по кнопке, сворачивается и не попадает в локальное хранилище', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 })
  const copied: string[] = []
  await page.exposeFunction('copyTranscript', (value: string) => { copied.push(value) })
  await page.addInitScript(() => Object.defineProperty(navigator, 'clipboard', {
    value: { writeText: (text: string) => Reflect.get(window, 'copyTranscript')(text) },
  }))
  const sent: string[] = []
  const text = 'Синтетическое сообщение. ' + 'Читаем без перехода по ссылке https://example.org. '.repeat(22)
  page.on('request', request => {
    if (new URL(request.url()).pathname.endsWith('/transcription')) sent.push(request.method())
  })
  await openVoice(page)
  // An uncompressed silent audio fixture keeps the real player running across
  // transcript layout changes without requiring the media service or FFmpeg.
  const wav = Buffer.alloc(44 + 30 * 8000, 128)
  wav.write('RIFF', 0)
  wav.writeUInt32LE(wav.length - 8, 4)
  wav.write('WAVEfmt ', 8)
  wav.writeUInt32LE(16, 16)
  wav.writeUInt16LE(1, 20)
  wav.writeUInt16LE(1, 22)
  wav.writeUInt32LE(8000, 24)
  wav.writeUInt32LE(8000, 28)
  wav.writeUInt16LE(1, 32)
  wav.writeUInt16LE(8, 34)
  wav.write('data', 36)
  wav.writeUInt32LE(wav.length - 44, 40)
  await page.route('**/v1/messages/*/attachment?variant=content', route =>
    route.fulfill({ contentType: 'audio/wav', body: wav }))
  await page.route('**/v1/messages/*/transcription', route => {
    const request = route.request()
    expect(new URL(request.url()).pathname).toBe('/v1/messages/' + id(501) + '/transcription')
    expect(request.headers()['x-membership-id']).toBe(id(301))
    expect(request.headers()['x-user-activity']).toBe(request.method() === 'POST' ? '1' : undefined)
    if (request.method() === 'POST') expect(request.postDataJSON()).toEqual({})
    if (sent.length === 1) return route.fulfill({ status: 202, json: { state: 'queued', poll_after_ms: 2000 } })
    return route.fulfill({ json: { state: 'ready', text } })
  })
  const action = button(page, 'Расшифровать')
  await expect(action).toHaveCount(1)
  await expect(page.getByText('На сервере SimpleChat')).toBeVisible()
  await button(page, 'Воспроизвести голосовое сообщение').click()
  await expect(button(page, 'Пауза')).toBeVisible()
  const position = page.getByLabel('Позиция воспроизведения', { exact: true })
  await position.press('ArrowRight')
  expect(sent).toEqual([])
  await action.focus()
  await page.keyboard.press('Enter')
  await expect(page.getByText('В очереди', { exact: true })).toBeVisible()
  await expect(page.getByText('Автоматическая расшифровка, возможны ошибки')).toBeVisible()
  expect(copied).toEqual([])
  await button(page, 'Копировать текст').click()
  await expect(page.getByText('Скопировано', { exact: true })).toBeVisible()
  expect(copied).toEqual([text])
  await button(page, 'Показать полностью').click()
  await expect(page.getByText(text.trim(), { exact: true })).toBeVisible()
  await expect(button(page, 'Свернуть расшифровку')).toBeInViewport()
  await expect(page.getByTestId('message-history').getByRole('link')).toHaveCount(0)
  await expect(button(page, 'Пауза')).toBeVisible()
  await expect(page.getByText(/^0:(0[6-9]|[12]\d) \/ 0:30$/)).toBeVisible()
  await button(page, 'Свернуть расшифровку').click()
  await expect(page.getByText(/Синтетическое сообщение/)).toHaveCount(0)
  await action.click()
  await expect(page.getByText(/Синтетическое сообщение/)).toBeVisible()
  expect(sent).toEqual(['POST', 'GET', 'POST'])
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toContain('Синтетическое сообщение')
})

test('Скрытая расшифровка не опрашивается, после возвращения проверяется доступ', async ({ page }) => {
  await openVoice(page)
  const calls: string[] = []
  await page.route('**/v1/messages/*/transcription', route => {
    calls.push(route.request().method())
    if (calls.length === 1) return route.fulfill({ status: 202, json: { state: 'running', poll_after_ms: 2000 } })
    return route.fulfill({ status: 404, json: { code: 'transcription_not_found' } })
  })
  await button(page, 'Расшифровать').click()
  await expect(page.getByText('Расшифровываем…', { exact: true })).toBeVisible()
  await page.context().setOffline(true)
  await expect(page.getByText('Нужно подключение к сети', { exact: true })).toBeVisible()
  await page.waitForTimeout(2600)
  expect(calls).toEqual(['POST'])
  await page.context().setOffline(false)
  await expect(page.getByText('Расшифровка недоступна', { exact: true })).toBeVisible()
  expect(calls).toEqual(['POST', 'GET'])
})

test('После ошибки явный повтор передаёт версию попытки, тишина не выдаётся за текст', async ({ page }) => {
  await openVoice(page)
  const requests: unknown[] = []
  await page.route('**/v1/messages/*/transcription', route => {
    requests.push(route.request().postDataJSON())
    return route.fulfill({ json: requests.length === 1
      ? { state: 'failed', retryable: true, retry_of: id(800) } : { state: 'no_speech' } })
  })
  await button(page, 'Расшифровать').click()
  await expect(page.getByText('Не удалось расшифровать', { exact: true })).toBeVisible()
  await button(page, 'Повторить').click()
  await expect(page.getByText('Речь не распознана', { exact: true })).toBeVisible()
  await expect(button(page, 'Копировать текст')).toHaveCount(0)
  expect(requests).toEqual([{}, { retry_of: id(800) }])
})

for (const reason of ['удаление сообщения', 'смена участия', 'выход в соседней вкладке', 'отключение функции']) {
  test('Открытая расшифровка очищается при изменении доступа — ' + reason, async ({ page }) => {
    const { notify, chat, capabilities, voice } = await openVoice(page)
    const text = 'Этот текст должен исчезнуть.'
    await page.route('**/v1/messages/*/transcription', route => route.fulfill({ json: { state: 'ready', text } }))
    await button(page, 'Расшифровать').click()
    await expect(page.getByText(text, { exact: true })).toBeVisible()
    if (reason === 'удаление сообщения') {
      chat.last_event_seq = '9'
      await page.route('**/v1/chats/*/events*', route => route.fulfill({ json: {
        membership_id: chat.membership_id, last_event_seq: '9', next_after: '9', has_more: false,
        events: [{ kind: 'message.deleted', seq: '9', entity_id: voice.message_id }],
        messages: [{ ...voice, updated_seq: '9', attachment: null, deleted_at: new Date().toISOString(), content_version: 2 }],
      } }))
      notify({ type: 'chat.changed', chat_id: chat.chat_id, last_event_seq: '9' })
      await expect(button(page, 'Воспроизвести голосовое сообщение')).toHaveCount(0)
    } else if (reason === 'выход в соседней вкладке') {
      await page.evaluate(() => {
        const key = 'simplechat.session.v1'
        const oldValue = localStorage.getItem(key)
        localStorage.removeItem(key)
        window.dispatchEvent(new StorageEvent('storage', { key, oldValue }))
      })
    } else {
      if (reason === 'смена участия') chat.membership_id = id(811)
      else capabilities.voice_transcription = false
      notify({ type: 'user.changed' })
    }
    await expect(page.getByText(text, { exact: true })).toHaveCount(0)
    await expect(button(page, 'Свернуть расшифровку')).toHaveCount(0)
  })
}

test('Голосовые сообщения — удержание, отмена, фиксация и совместимость с черновиком', async ({
  page, browser, baseURL,
}) => {
  test.skip(process.env.SIMPLECHAT_E2E_VOICE !== '1', 'Requires SIMPLECHAT_VOICE_MESSAGES=1')
  test.setTimeout(100_000)
  const [a, b] = invitePair('VOICE_A', 'VOICE_B')
  const suffix = randomBytes(6).toString('hex')
  const peer = 'boris_' + suffix
  const bob = await browser.newPage({ baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' })
  const local = process.env.SIMPLECHAT_E2E_LOCAL_TRANSCRIPTION === '1'
  if (local) {
    await page.addInitScript(() => {
      Object.defineProperty(navigator, 'hardwareConcurrency', { value: 8 })
      Object.defineProperty(navigator, 'deviceMemory', { value: 8 })
    })
  }
  if (process.env.SIMPLECHAT_E2E_TRANSCRIPTION === '1') {
    // Force a real server fallback, then let the other client reuse the result.
    await bob.addInitScript(() => Object.defineProperty(navigator, 'hardwareConcurrency', { value: 2 }))
  }
  // Keep the browser's real recorder and container. No microphone or real speech.
  await page.addInitScript(() => {
    let graph: AudioContext
    document.addEventListener('click', () => {
      graph ??= new AudioContext()
      void graph.resume()
    })
    Object.defineProperty(MediaDevices.prototype, 'getUserMedia', { value: async () => {
      if (document.body.dataset.denyVoice) throw new DOMException('Denied', 'NotAllowedError')
      if (document.body.dataset.delayVoice) {
        await new Promise(resolve => window.addEventListener('grant-voice', resolve, { once: true }))
      }
      await graph.resume()
      const stream = graph.createMediaStreamDestination()
      const silence = graph.createConstantSource()
      silence.offset.value = 0
      silence.connect(stream)
      silence.start()
      if (document.body.dataset.delayVoice) {
        const [track] = stream.stream.getAudioTracks()
        setTimeout(() => { document.body.dataset.lateTrack = track.readyState }, 100)
      }
      return stream.stream
    } })
  })
  const published: string[] = []
  let uploads = 0
  page.on('request', request => {
    if (request.method() !== 'POST') return
    const path = new URL(request.url()).pathname
    if (path === '/v1/uploads') uploads++
    if (path.endsWith('/messages')) published.push(request.postDataJSON().kind)
  })
  const mic = button(page, 'Записать голосовое сообщение')
  const send = button(page, 'Отправить')
  const hold = async () => {
    const rect = await (await mic.isVisible() ? mic : send).boundingBox()
    if (!rect) throw new Error('Missing send button')
    const x = rect.x + rect.width / 2, y = rect.y + rect.height / 2
    await page.mouse.move(x, y)
    await page.mouse.down()
    await expect(page.getByText(/← Отмен/)).toBeVisible()
    return { x, y }
  }
  try {
    await Promise.all([register(page, a, 'alisa_' + suffix, 'Алиса'), register(bob, b, peer, 'Борис')])
    await page.bringToFront()
    await button(page, 'Новый чат').click()
    await find(page, peer)
    await button(page, 'Открыть чат').click()
    await mic.click()
    await expect(page.getByText('Удерживайте для записи')).toBeVisible()
    const partial = await hold()
    await page.waitForTimeout(1400)
    await page.mouse.move(partial.x - 45, partial.y)
    await page.mouse.up()
    await expect(button(page, 'Удалить запись')).toBeVisible()
    await button(page, 'Воспроизвести голосовое сообщение').click()
    await button(page, 'Пауза').click()
    await expect(button(page, 'Воспроизвести голосовое сообщение')).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(mic).toBeVisible()
    const draft = field(page, 'Сообщение')
    await draft.fill('Мой черновик')
    await page.evaluate(() => { document.body.dataset.delayVoice = '1' })
    await send.hover()
    await page.mouse.down()
    await expect(page.getByText('Включаем микрофон…')).toBeVisible()
    await page.mouse.up()
    await page.evaluate(() => { window.dispatchEvent(new Event('grant-voice')) })
    await expect(page.locator('body')).toHaveAttribute('data-late-track', 'ended')
    await page.evaluate(() => {
      delete document.body.dataset.delayVoice
      document.body.dataset.denyVoice = '1'
    })
    await send.hover()
    await page.mouse.down()
    await expect(page.getByText('Разрешите доступ к микрофону в настройках.')).toBeVisible()
    await page.mouse.up()
    await page.evaluate(() => { delete document.body.dataset.denyVoice })
    await expect(draft).toHaveValue('Мой черновик')
    await button(page, 'Прикрепить файл').click()
    await page.getByText('Записать голосовое сообщение', { exact: true }).click()
    await expect(button(page, 'Остановить запись')).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(send).toBeVisible()
    const cancel = await hold()
    await page.mouse.move(cancel.x - 100, cancel.y)
    await page.mouse.up()
    await expect(draft).toHaveValue('Мой черновик')
    const lock = await hold()
    await page.mouse.move(lock.x, lock.y - 85)
    await page.mouse.up()
    await expect(button(page, 'Остановить запись')).toBeVisible()
    await page.waitForTimeout(1400)
    await button(page, 'Остановить запись').click()
    await expect(button(page, 'Воспроизвести голосовое сообщение')).toBeVisible()
    await page.keyboard.press('Enter')
    await button(page, 'Удалить запись').click()
    expect(uploads).toBe(0)
    expect(published).toEqual([])
    await hold()
    await page.waitForTimeout(1800)
    await page.mouse.up()
    const play = 'Воспроизвести голосовое сообщение'
    await expect(button(page, play)).toBeVisible({ timeout: 25_000 })
    await expect(draft).toHaveValue('Мой черновик')
    expect(uploads).toBe(1)
    expect(published).toEqual(['voice'])
    await send.click()
    await expect(draft).toHaveValue('')
    await expect(mic).toBeVisible()
    await bob.bringToFront()
    await bob.getByTestId('chat-row-' + page.url().split('/').pop()).click()
    await button(bob, play).click()
    await expect(button(bob, 'Пауза')).toBeVisible()
    await expect(button(bob, play)).toBeVisible()
    await expect(bob.getByTestId('message-history').getByText('Мой черновик', { exact: true })).toBeVisible()
    if (local) {
      await page.bringToFront()
      const methods: string[] = []
      page.on('request', request => {
        if (request.url().endsWith('/transcription')) methods.push(request.method())
      })
      const model = page.waitForResponse(response => response.url().endsWith('/asr/model.tzf.gz') && response.ok())
      await button(page, 'Расшифровать').click()
      await model
      await expect(page.getByText('Речь не распознана', { exact: true })).toBeVisible()
      expect(methods).toEqual(['GET', 'GET'])
      await button(page, 'Свернуть расшифровку').click()
      await bob.bringToFront()
    }
    if (process.env.SIMPLECHAT_E2E_TRANSCRIPTION === '1') {
      // The test recorder emits silence. A no_speech result is cacheable too.
      const read = (owner: Page) => owner.waitForResponse(async response =>
        new URL(response.url()).pathname.endsWith('/transcription') && response.status() === 200 &&
        ['ready', 'no_speech', 'failed'].includes((await response.json()).state),
      { timeout: 45_000 })
      const [first] = await Promise.all([read(bob), button(bob, 'Расшифровать').click()])
      const result = await first.json()
      expect(['no_speech', 'ready']).toContain(result.state)
      expect(Object.keys(result).sort()).toEqual(result.state === 'ready' ? ['state', 'text'] : ['state'])
      const label = result.state === 'no_speech' ? 'Речь не распознана' : 'Автоматическая расшифровка, возможны ошибки'
      await expect(bob.getByText(label, { exact: true })).toBeVisible()
      await page.bringToFront()
      await expect(button(page, 'Свернуть расшифровку')).toHaveCount(0)
      const [second] = await Promise.all([read(page), button(page, 'Расшифровать').click()])
      if (local) expect(second.request().method()).toBe('GET')
      expect(await second.json()).toEqual(result)
      await expect(page.getByText(label, { exact: true })).toBeVisible()
    }
  } finally { await bob.close() }
})
