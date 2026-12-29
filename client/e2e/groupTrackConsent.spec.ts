import { randomUUID } from 'node:crypto'
import { groupMediaBundle } from './fixtures/groupMediaBundle'
import { expect, test, type Page } from '@playwright/test'
import type {} from './fixtures/groupMedia'
import { installPicker } from './fixtures/screenPicker'

const origin = 'http://127.0.0.1:' + Number(process.env.SIMPLECHAT_SFU_PROBE_PORT ?? 17887)
const server = 'ws://127.0.0.1:' + Number(process.env.SIMPLECHAT_SFU_PORT ?? 17880)

test.skip(process.env.SIMPLECHAT_E2E_GROUP_SCREEN !== '1', 'Run on the isolated ops/livekit/probe stack')
test.use({ launchOptions: { args: [
  '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream',
  '--autoplay-policy=no-user-gesture-required',
] } })

async function watching(page: Page, host: string) {
  return page.evaluate(host => {
    const track = window.media?.participants.find(p => p.identity === host)
    const decoded = [...document.querySelectorAll('video')].some(element => element.videoWidth > 0)
    return { subscribed: !!track?.watching, decoded }
  }, host)
}

test('screen admission follows the current list of approved viewers', async ({ browser }) => {
  const content = await groupMediaBundle()
  const room = 'sc-' + randomUUID()
  const pages = await Promise.all([browser.newPage(), browser.newPage(), browser.newPage()])
  const [presenter, first, second] = pages
  try {
    const [host, viewerA, viewerB] = await Promise.all(pages.map(async (page, index) => {
      const response = await fetch(origin + '/token', {
        method: 'POST', body: JSON.stringify({ room, screen: !index }),
      })
      expect(response.status).toBe(200)
      const { identity, token } = await response.json() as { identity: string; token: string }
      await page.goto(origin)
      await page.addScriptTag({ content })
      if (!index) await installPicker(page)
      await page.evaluate(options => window.join(options), { url: server, token, camera: false, mic: true })
      await expect.poll(() => page.evaluate(() => window.media?.participants.length)).toBe(3)
      return identity
    }))
    await presenter.evaluate(id => window.media!.setSharing(true, [id]), viewerA)
    // Both clients request a subscription. Only viewerA is allowed.
    for (const page of [first, second]) {
      await page.evaluate(id => window.media!.acceptScreen(id, true), host)
    }
    const active = { subscribed: true, decoded: true }
    const hidden = { subscribed: false, decoded: false }
    await expect.poll(() => watching(first, host)).toEqual(active)
    expect(await watching(second, host)).toEqual(hidden)
    await presenter.evaluate(id => window.media!.updateViewers([id]), viewerB)
    await expect.poll(() => watching(second, host)).toEqual(active)
    await expect.poll(() => watching(first, host)).toEqual(hidden)
    await presenter.evaluate(() => window.media!.setSharing(false))
    // A delayed roster snapshot after a stop must never open the picker again.
    await presenter.evaluate(id => window.media!.updateViewers([id]), viewerA)
    expect(await presenter.evaluate(() => window.media!.sharing)).toBe(false)
    await expect.poll(() => watching(second, host)).toEqual(hidden)
    expect(await watching(first, host)).toEqual(hidden)
    for (const page of pages) expect(await page.evaluate(() => window.media?.mic)).toBe(true)
  } finally { await Promise.all(pages.map(page => page.close())) }
})
