import { randomBytes } from 'node:crypto'
import { expect, test } from '@playwright/test'
import { button, field, find, register } from './chat'
import { invitePair } from './invites'

test('Голосовые сообщения — удержание, отмена, фиксация и совместимость с черновиком', async ({
  page, browser, baseURL,
}) => {
  test.skip(process.env.SIMPLECHAT_E2E_VOICE !== '1', 'Requires SIMPLECHAT_VOICE_MESSAGES=1')
  test.setTimeout(100_000)
  const [a, b] = invitePair('VOICE_A', 'VOICE_B')
  const suffix = randomBytes(6).toString('hex')
  const peer = 'boris_' + suffix
  const bob = await browser.newPage({ baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' })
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
  } finally { await bob.close() }
})
