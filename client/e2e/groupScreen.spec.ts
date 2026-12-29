import { randomBytes } from 'node:crypto'
import { expect, test, type Page } from '@playwright/test'
import { button, field, register } from './chat'
import { invitePair } from './invites'
import { installPicker } from './fixtures/screenPicker'

test.skip(process.env.SIMPLECHAT_E2E_GROUP_CALLS !== '1', 'Requires isolated Calls + LiveKit with guests and screen enabled')
test.skip(({ browserName }) => browserName !== 'chromium', 'Uses Chromium virtual devices')
test.use({ launchOptions: { args: [
  '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream',
  '--autoplay-policy=no-user-gesture-required',
] } })

async function join(page: Page, host: Page, name: string) {
  await button(page, 'Включить микрофон').click()
  await button(page, 'Запросить вход').click()
  await button(host, 'Участники и приглашения').click()
  await button(host, 'Принять · ' + name).click()
  await expect(button(host, 'Принять · ' + name)).toHaveCount(0)
  await button(host, 'Вернуться к звонку').click()
  await expect(page.getByTestId('room-gallery')).toBeVisible()
}

async function decoded(page: Page) {
  return page.evaluate(() => [...document.querySelectorAll('video')].some(element => element.videoWidth > 0))
}

test('Согласие зрителя, отказ и повторный запрос во время показа экрана', async ({ browser, page: host, baseURL }) => {
  test.setTimeout(120_000)
  const [a, b] = invitePair('GSA', 'GSB')
  const suffix = randomBytes(5).toString('hex')
  const context = () => browser.newContext({ baseURL, ignoreHTTPSErrors: true, serviceWorkers: 'block' })
  const [user, anon] = await Promise.all([context(), context()])
  try {
    const [member, guest] = await Promise.all([user.newPage(), anon.newPage()])
    await Promise.all([register(host, a, 'screen_' + suffix, 'Алиса'), register(member, b, 'viewer_' + suffix, 'Борис')])
    await installPicker(host)
    await button(host, 'Новый чат').click()
    await button(host, 'Создать звонок').click()
    await button(host, 'Включая гостей без аккаунта').click()
    const [created] = await Promise.all([
      host.waitForResponse(res => new URL(res.url()).pathname === '/v1/calls/rooms' && res.request().method() === 'POST'),
      button(host, 'Создать ссылку на звонок').click(),
    ])
    expect(created.ok()).toBe(true)
    const { code } = await created.json()
    await button(host, 'Включить микрофон').click()
    await button(host, 'Начать звонок').click()
    await expect(host.getByTestId('room-gallery')).toBeVisible()
    try { await Promise.all([guest, member].map(page => page.goto('/call/' + code))) }
    catch { throw new Error('Не удалось открыть ссылку звонка') }
    await join(member, host, 'Борис')
    await field(guest, 'Ваше имя').fill('Лена')
    await button(guest, 'Продолжить как гость').click()
    await join(guest, host, 'Лена')
    await button(host, 'Предложить показ экрана').click()
    await expect(button(host, 'Выбрать экран')).toHaveCount(0)
    await button(member, 'Смотреть экран').click()
    await button(host, 'Разрешить просмотр').click()
    await button(host, 'Выбрать экран').click()
    await expect.poll(() => decoded(member)).toBe(true)
    await button(guest, 'Смотреть экран').click()
    await button(host, 'Отклонить просмотр').click()
    await expect(button(guest, 'Смотреть экран')).toBeVisible()
    expect(await decoded(guest)).toBe(false)
    await button(guest, 'Смотреть экран').click()
    await button(host, 'Разрешить просмотр').click()
    await expect.poll(() => decoded(guest)).toBe(true)
    await button(member, 'Прекратить просмотр').click()
    await expect.poll(() => decoded(member)).toBe(false)
    expect(await decoded(guest)).toBe(true)
    await button(host, 'Остановить показ').click()
    await expect.poll(() => decoded(guest)).toBe(false)
    await expect(button(host, 'Выключить микрофон')).toBeVisible()
    await button(host, 'Участники и приглашения').click()
    await button(host, 'Завершить для всех').click()
    await button(host, 'Завершить для всех').click()
  } finally { await Promise.all([user.close(), anon.close()]) }
})
