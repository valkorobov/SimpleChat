// Run against probe/compose.yaml ONLY. No account or real installation is used.
import { createRequire } from 'node:module'
import { randomUUID } from 'node:crypto'
import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { setTimeout as sleep } from 'node:timers/promises'
import assert from 'node:assert/strict'

const root = new URL('../../../client/', import.meta.url)
const { chromium } = createRequire(new URL('package.json', root))('@playwright/test')
const sdk = fileURLToPath(new URL('node_modules/livekit-client/dist/livekit-client.umd.js', root))
const fixture = 'http://127.0.0.1:' + Number(process.env.SIMPLECHAT_SFU_PROBE_PORT || 17887)
const server = 'ws://127.0.0.1:' + Number(process.env.SIMPLECHAT_SFU_PORT || 17880)
const [count = '3', seconds = '10', mode = 'video', scenario = 'revoke', route = 'auto'] =
  process.argv.slice(2)
const size = Number(count),
  duration = Number(seconds)
assert([3, 4, 6, 8].includes(size), 'Choose 3, 4, 6 or 8 clients')
assert(Number.isSafeInteger(duration) && duration >= 2 && duration <= 3600)
assert(['audio', 'one', 'video', 'screen'].includes(mode))
assert(['revoke', 'outage', 'leave', 'reconnect'].includes(scenario))
assert(['auto', 'turn', 'tcp'].includes(route))
const room = 'sc-' + randomUUID()
function resourceSample() {
  const container = process.env.SIMPLECHAT_SFU_PROBE_CONTAINER
  if (!container) return
  assert(/^sc-livekit-qa-[a-z0-9-]+-livekit-1$/.test(container))
  const rows = execFileSync(
    'docker',
    [
      'exec',
      container,
      'sh',
      '-c',
      `
    awk '/^usage_usec / {print $2}' /sys/fs/cgroup/cpu.stat
    for fn in /proc/[0-9]*/comm; do
      read -r name < "$fn"
      case "$name" in
        gate|livekit-server) awk -v name="$name" '/^Pss:/ {print name,$2}' "\${fn%/*}"/smaps_rollup ;;
      esac
    done
  `,
    ],
    { encoding: 'utf8' },
  )
    .trim()
    .split('\n')
  const cpuUs = Number(rows.shift())
  assert(Number.isSafeInteger(cpuUs))
  const pss = Object.fromEntries(rows.map((row) => row.split(' ')))
  const mib = (key) => (pss[key] ? +(Number(pss[key]) / 1024).toFixed(1) : null)
  return { cpuUs, pssMiB: { livekit: mib('livekit-server'), gateway: mib('gate') }, time: performance.now() }
}
async function post(path, values = {}) {
  const r = await fetch(fixture + path, { method: 'POST', body: JSON.stringify({ room, ...values }) })
  assert.equal(r.status, 200, path)
  return r.json()
}

// Measure actual received streams. A subscription or a visible tile by itself
// does not prove that the browser decoded a single packet.
async function join({ token, server, mode, index, route }) {
  const { Room, RoomEvent, Track } = window.LivekitClient
  const pcs = []
  window.RTCPeerConnection = new Proxy(window.RTCPeerConnection, {
    construct(Target, args) {
      const pc = new Target(...args)
      if (route === 'tcp') {
        const accept = pc.addIceCandidate.bind(pc)
        const describe = pc.setRemoteDescription.bind(pc)
        pc.addIceCandidate = (ice) => (/ udp /i.test(ice?.candidate) ? Promise.resolve() : accept(ice))
        pc.setRemoteDescription = (s) =>
          describe({
            type: s.type,
            sdp: s.sdp.replace(/^a=candidate:.* udp .*\r?\n/gim, ''),
          })
      }
      pcs.push(pc)
      return pc
    },
  })
  const call = (window.call = new Room({
    ...(route === 'turn' ? { singlePeerConnection: false } : {}),
    dynacast: false,
    adaptiveStream: false,
    publishDefaults: {
      simulcast: false,
      videoCodec: 'vp8',
      videoEncoding: { maxBitrate: 300000, maxFramerate: 15 },
    },
    videoCaptureDefaults: { resolution: { width: 320, height: 180, frameRate: 15 } },
  }))
  call.on(RoomEvent.TrackSubscribed, (track) => {
    const node = track.attach()
    node.autoplay = true
    document.body.appendChild(node)
    node.play().catch(() => {})
  })
  call.on(RoomEvent.Disconnected, () => (window.disconnected = true))
  call.on(RoomEvent.Reconnected, () => (window.reconnected = true))
  const start = performance.now()
  await call.connect(server, token, route === 'turn' ? { rtcConfig: { iceTransportPolicy: 'relay' } } : {})
  const previous = new Map()
  const streams = (window.stats = async (checkpoint = false) => {
    const reports = await Promise.all(
      pcs.filter((pc) => pc.connectionState !== 'closed').map((pc) => pc.getStats()),
    )
    const rows = reports.flatMap((r) => [...r.values()])
    const incoming = rows.filter((s) => s.type === 'inbound-rtp')
    const audio = incoming.filter((s) => s.kind === 'audio' && s.totalSamplesReceived > 0)
    const video = incoming.filter((s) => s.kind === 'video' && s.framesDecoded > 0)
    if (checkpoint) {
      for (const stream of [...audio, ...video]) {
        const counter = stream.kind === 'audio' ? stream.totalSamplesReceived : stream.framesDecoded
        if (previous.has(stream.id) && counter <= previous.get(stream.id))
          throw new Error('Remote ' + stream.kind + ' stopped advancing')
        previous.set(stream.id, counter)
      }
    }
    const sum = (items, key) => items.reduce((total, row) => total + (row[key] || 0), 0)
    const active = rows.filter((s) => s.type === 'candidate-pair' && s.nominated && s.state === 'succeeded')
    return {
      audio: audio.length,
      video: video.length,
      minSamples: Math.min(...audio.map((s) => s.totalSamplesReceived)),
      minFrames: video.length ? Math.min(...video.map((s) => s.framesDecoded)) : 0,
      samples: sum(audio, 'totalSamplesReceived'),
      frames: sum(video, 'framesDecoded'),
      dropped: sum(video, 'framesDropped'),
      recv: sum(incoming, 'bytesReceived'),
      sent: sum(
        rows.filter((s) => s.type === 'outbound-rtp'),
        'bytesSent',
      ),
      packetsLost: sum(incoming, 'packetsLost'),
      packets: sum(incoming, 'packetsReceived'),
      jitterMs: Math.round(1000 * Math.max(0, ...incoming.map((s) => s.jitter || 0))),
      rttMs: Math.round(1000 * Math.max(0, ...active.map((s) => s.currentRoundTripTime || 0))),
      paths: active.map((p) => {
        const local = rows.find((s) => s.id === p.localCandidateId)
        return local?.candidateType === 'relay' ? 'turn' : local?.protocol
      }),
    }
  })
  window.first = {}
  const clock = setInterval(async () => {
    const s = await streams()
    if (s.audio && !window.first.audio) window.first.audio = Math.round(performance.now() - start)
    if (s.video && !window.first.video) window.first.video = Math.round(performance.now() - start)
  }, 80)
  window.stopClock = () => clearInterval(clock)
  await call.localParticipant.setMicrophoneEnabled(true)
  if (mode === 'video' || (mode === 'one' && index === 0)) await call.localParticipant.setCameraEnabled(true)
  if (mode === 'screen' && index === 0) {
    const canvas = document.createElement('canvas')
    canvas.width = 960
    canvas.height = 540
    const ctx = canvas.getContext('2d')
    setInterval(() => {
      ctx.fillStyle = 'navy'
      ctx.fillRect(0, 0, 960, 540)
      ctx.fillStyle = 'white'
      ctx.font = '40px sans-serif'
      ctx.fillText(String(performance.now()), 200, 250)
    }, 100)
    await call.localParticipant.publishTrack(canvas.captureStream(10).getVideoTracks()[0], {
      source: Track.Source.ScreenShare,
    })
  }
}

async function test(browser) {
  const pages = await Promise.all(Array.from({ length: size }, () => browser.newPage()))
  const credentials = await Promise.all(
    pages.map((_, i) => post('/token', { screen: mode === 'screen' && i === 0 })),
  )
  await Promise.all(
    pages.map(async (p) => {
      await p.goto(fixture)
      await p.addScriptTag({ path: sdk })
    }),
  )
  const all = (fn) => Promise.all(pages.map((p) => p.evaluate(fn)))
  await Promise.all(
    pages.map((p, index) =>
      p.evaluate(join, { server, mode, index, token: credentials[index].token, route }),
    ),
  )
  const target = (i) => (mode === 'video' ? size - 1 : mode === 'audio' || i === 0 ? 0 : 1)
  const sample = () => all(() => window.stats())
  let before
  for (let i = 0; i < 100; i++) {
    before = await sample()
    if (before.every((s, i) => s.audio === size - 1 && s.video === target(i))) break
    await sleep(200)
  }
  assert(
    before.every((s, i) => s.audio === size - 1 && s.video === target(i)),
    'Missing decoded streams ' + JSON.stringify(before),
  )
  await sleep(100)
  const timings = await all(() => {
    window.stopClock()
    return window.first
  })
  before = await all(() => window.stats(true))
  const resourcesBefore = resourceSample()
  const start = performance.now()
  let after = before
  const checkpoints = []
  function cpu(a, b) {
    return +((b.cpuUs - a.cpuUs) / (b.time - a.time) / 10).toFixed(2)
  }
  let previous = resourcesBefore
  const deadline = start + duration * 1000
  let t = start
  while (t < deadline) {
    const targetTime = t + 11000 >= deadline ? deadline : t + 10000
    await sleep(Math.max(0, targetTime - performance.now()))
    const frames = await all(() => window.stats(true))
    for (const [i, s] of frames.entries()) {
      assert.equal(s.audio, size - 1)
      assert.equal(s.video, target(i))
      if (route !== 'auto')
        assert(s.paths.length > 0 && s.paths.every((p) => p === route), 'Unexpected route ' + s.paths)
      assert(s.minSamples > after[i].minSamples)
      if (s.video) assert(s.minFrames > after[i].minFrames)
    }
    after = frames
    // A slow Docker sample may span a full interval. Do not compare two
    // near-simultaneous frames while catching up with a delayed observer.
    t = Math.max(performance.now(), targetTime)
    if (duration >= 60 && previous) {
      const current = resourceSample()
      const checkpoint = {
        elapsed: Math.round((current.time - start) / 1000),
        cpuPct: cpu(previous, current),
        pssMiB: current.pssMiB,
      }
      checkpoints.push(checkpoint)
      if (checkpoints.length % 6 === 0) console.error(JSON.stringify(checkpoint))
      previous = current
    }
  }
  const elapsed = (performance.now() - start) / 1000
  const resourcesAfter = checkpoints.length ? previous : resourceSample()
  const refreshed = await pages[0].evaluate(() => window.call.engine.token)
  const rate = (key) =>
    Number(((after.reduce((n, r, i) => n + r[key] - before[i][key], 0) * 8) / elapsed / 1e6).toFixed(3))
  const result = {
    size,
    mode,
    scenario,
    route,
    duration,
    firstMs: timings,
    receiveMbps: rate('recv'),
    publishMbps: rate('sent'),
    receivers: after,
  }
  if (resourcesAfter) {
    result.cpuPct = cpu(resourcesBefore, resourcesAfter)
    result.pssMiB = resourcesAfter.pssMiB
    if (checkpoints.length) result.checkpoints = checkpoints
  }
  if (scenario === 'reconnect') {
    const began = performance.now()
    await pages[0].evaluate(() => window.call.simulateScenario('full-reconnect'))
    await pages[0].waitForFunction(() => window.reconnected, null, { timeout: 15000 })
    await pages[0].waitForFunction(
      async (n) => {
        const current = await window.stats()
        return current.audio === n - 1 && current.minSamples > 0
      },
      size,
      { timeout: 10000 },
    )
    result.reconnectMs = Math.round(performance.now() - began)
  } else if (scenario !== 'leave') {
    const began = performance.now()
    const { identity, token } = credentials[0]
    await post(scenario === 'outage' ? '/outage' : '/revoke', { identity })
    if (scenario === 'revoke') {
      assert(refreshed && refreshed !== token, 'Missing refresh token')
      for (const testToken of [token, refreshed]) {
        for (const endpoint of ['/rtc', '/rtc/v1']) {
          const res = await fetch(server.replace('ws:', 'http:') + endpoint + '?access_token=' + testToken)
          const claims = JSON.parse(Buffer.from(testToken.split('.')[1], 'base64url'))
          assert.equal(res.status, claims.exp * 1000 <= Date.now() ? 401 : 403, 'Unapproved signal')
        }
      }
      result.blockedOriginalAndRefresh = true
    }
    const affected = scenario === 'outage' ? pages : pages.slice(0, 1)
    await Promise.all(
      affected.map((p) =>
        p.waitForFunction(() => window.disconnected, null, { timeout: scenario === 'outage' ? 30000 : 8000 }),
      ),
    )
    result.disconnectMs = Math.round(performance.now() - began)
    if (scenario === 'revoke') {
      await Promise.all(
        pages
          .slice(1)
          .map((p) =>
            p.waitForFunction((n) => window.call.remoteParticipants.size === n, size - 2, { timeout: 5000 }),
          ),
      )
    }
  }
  console.log(JSON.stringify(result))
}

const browser = await chromium.launch({
  args: [
    '--use-fake-device-for-media-stream',
    '--use-fake-ui-for-media-stream',
    '--autoplay-policy=no-user-gesture-required',
    '--disable-background-timer-throttling',
    '--disable-renderer-backgrounding',
  ],
})
try {
  await test(browser)
} catch (e) {
  // Do not let stack traces expose signaling URLs or bearer tokens.
  console.error(
    String(e.message)
      .replace(/(access_token=|eyJ)[^&\s]*/g, '[redacted]')
      .slice(0, 1000),
  )
  process.exitCode = 1
} finally {
  await browser.close()
}
