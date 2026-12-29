// macOS only. Uses the disposable probe, an existing Release simulator app
// and two Chromium publishers. Does not read the user's simulator or capture
// real cameras. Only a temporary copy of the app receives the test JS entry.
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { setTimeout as sleep } from 'node:timers/promises'
import { fileURLToPath } from 'node:url'

const [input, mode = 'turn'] = process.argv.slice(2)
assert(input?.endsWith('/Release-iphonesimulator/SimpleChat.app'), 'Supply the built Release simulator .app path')
assert(['auto', 'turn'].includes(mode))
const app = resolve(input)
const apiPort = Number(process.env.SIMPLECHAT_SFU_PROBE_PORT ?? 17887)
const sfuPort = Number(process.env.SIMPLECHAT_SFU_PORT ?? 17880)
const origin = 'http://127.0.0.1:' + apiPort
const server = 'ws://127.0.0.1:' + sfuPort
const room = 'sc-' + randomUUID()
const client = fileURLToPath(new URL('../../../client/', import.meta.url))
process.chdir(client)
const { chromium } = createRequire(join(client, 'package.json'))('@playwright/test')
const { groupMediaBundle } = await import('../../../client/e2e/fixtures/groupMediaBundle.ts')
const fixture = await fetch(origin, { redirect: 'error' })
assert((await fixture.text()).includes('Local LiveKit benchmark'), 'Start the isolated probe first')

function simctl(...args) {
  return execFileSync('xcrun', ['simctl', ...args], { encoding: 'utf8',
    env: { ...process.env, SIMCTL_CHILD_SIMPLECHAT_GROUP_PROBE_RELAY: mode === 'turn' ? '1' : '0' },
  }).trim()
}

async function publish(browser, content) {
  const page = await browser.newPage()
  const response = await fetch(origin + '/token', {
    method: 'POST', body: JSON.stringify({ room }), redirect: 'error',
  })
  assert.equal(response.status, 200)
  const { token } = await response.json()
  await page.goto(origin)
  await page.addScriptTag({ content })
  await page.evaluate(options => window.join(options), { url: server, token, mic: true, camera: true })
  await page.waitForFunction(() => window.media?.camera && window.media?.mic, undefined, { timeout: 15_000 })
  return page
}

// The generated camera image is strongly coloured. The lobby and status
// lines in the simulator fixture are grayscale. Require frames in both tiles.
async function received(page, screenshot) {
  return page.evaluate(async data => {
    const image = new Image()
    image.src = 'data:image/png;base64,' + data
    await image.decode()
    const canvas = document.createElement('canvas')
    canvas.width = 120
    canvas.height = Math.round(canvas.width * image.height / image.width)
    const ctx = canvas.getContext('2d')
    ctx.drawImage(image, 0, 0, canvas.width, canvas.height)
    return [0, 1].filter(index => {
      const row = Math.round(120 * (0.32 + index * 0.6))
      const pixels = ctx.getImageData(5, row + 12, 110, 30).data
      let coloured = 0
      for (let i = 0; i < pixels.length; i += 4) {
        const [r, g, b] = pixels.subarray(i, i + 3)
        if (Math.max(r, g, b) - Math.min(r, g, b) > 60) coloured++
      }
      return coloured > 500
    }).length
  }, readFileSync(screenshot).toString('base64'))
}

const dir = mkdtempSync(join(tmpdir(), 'simplechat-ios-receive-'))
const copy = join(dir, 'SimpleChat.app')
let device, browser
try {
  const content = await groupMediaBundle()
  execFileSync('ditto', [app, copy])
  execFileSync('node_modules/.bin/expo', [
    'export:embed', '--platform', 'ios', '--entry-file', 'e2e/fixtures/groupMediaSimulator.tsx',
    '--bundle-output', join(copy, 'main.jsbundle'), '--dev', 'false', '--minify', 'true', '--max-workers', '2',
  ], { env: { ...process.env, EXPO_PUBLIC_GROUP_PROBE_ROOM: room, EXPO_PUBLIC_GROUP_PROBE_PORT: String(apiPort),
    EXPO_PUBLIC_GROUP_PROBE_SFU_PORT: String(sfuPort) } })
  device = simctl('create', 'SimpleChat RTC QA ' + randomUUID().slice(0, 8),
    'com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro', 'com.apple.CoreSimulator.SimRuntime.iOS-27-0')
  console.log('Temporary simulator', device)
  simctl('boot', device)
  simctl('bootstatus', device)
  simctl('install', device, copy)
  browser = await chromium.launch({ args: [
    '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream',
    '--autoplay-policy=no-user-gesture-required',
  ] })
  const peers = await Promise.all([publish(browser, content), publish(browser, content)])
  simctl('launch', device, 'dev.simplechat.mobile')
  let frames = 0
  let joined = false
  for (let i = 0; i < 10 && frames < 2; i++) {
    await sleep(2500)
    const active = await peers[0].evaluate(() => window.media?.participants.length === 3)
    if (!active && joined) break
    if (!active) continue
    joined = true
    const frame = join(dir, 'fixture-' + i + '.png')
    simctl('io', device, 'screenshot', frame)
    frames = await received(peers[0], frame)
  }
  console.log({ mode, joined, frames })
  if (frames !== 2) {
    const report = simctl('spawn', device, 'log', 'show', '--last', '1m', '--predicate',
      'process == "SimpleChat" AND eventMessage CONTAINS "Group media connect failed"')
    console.log(report.match(/Group media connect failed \(\d+\)/g) ?? [])
    throw new Error('Did not see both remote cameras in the iOS simulator')
  }
} finally {
  try {
    await browser?.close()
  } finally {
    if (device) {
      try { simctl('shutdown', device) } finally { simctl('delete', device) }
    }
    rmSync(dir, { recursive: true, force: true })
  }
}
