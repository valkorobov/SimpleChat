// Verify the backend's ephemeral credentials with two real Chromium peers.
// Only loopback listeners are allowed. Never print SDP, addresses or credentials.
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const require = createRequire(new URL('../../client/package.json', import.meta.url))
const { chromium } = require('@playwright/test')
const servers = JSON.parse(execFileSync('.venv/bin/python', ['-c', `
from simplechat.calls.infrastructure.config import CallConfig
import json
config = CallConfig.load()
print(json.dumps([[s.model_dump(exclude_none=True) for s in config.ice_servers()] for i in range(2)]))
`], {
  cwd: new URL('../../backend/', import.meta.url),
  env: { ...process.env, SIMPLECHAT_CALLS: '1', SIMPLECHAT_TURN_RELAY_ONLY: '0' },
  encoding: 'utf8',
}))
for (const list of servers) {
  if (!list.length || list.some(s => s.urls.some(url => !/^turn:127\.0\.0\.1:55347\?transport=(tcp|udp)$/.test(url)))) {
    throw new Error('Use the isolated local TURN configuration')
  }
}

delete process.env.SIMPLECHAT_TURN_SECRET
const browser = await chromium.launch({
  args: [
    '--force-webrtc-ip-handling-policy=disable_non_proxied_udp',
    '--use-fake-device-for-media-stream',
    '--use-fake-ui-for-media-stream',
  ],
})
try {
  const page = await browser.newPage()
  await page.route('**/*', route => route.fulfill({ contentType: 'text/html', body: '<html></html>' }))
  await page.goto('https://simplechat.test/')
  const result = await page.evaluate(async lists => {
    const peers = lists.map(iceServers => new RTCPeerConnection({ iceServers, iceTransportPolicy: 'all' }))
    const [a, b] = peers
    // Both tracks are synthetic. Check actual inbound media, not just ICE.
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: true })
    const queue = [[], []]
    for (const [i, pc] of peers.entries()) {
      for (const track of stream.getTracks()) pc.addTrack(track, stream)
      const peer = peers[1 - i]
      pc.onicecandidate = ({ candidate }) => {
        if (!candidate) return
        if (peer.remoteDescription) void peer.addIceCandidate(candidate)
        else queue[1 - i].push(candidate)
      }
    }
    await a.setLocalDescription(await a.createOffer())
    await b.setRemoteDescription(a.localDescription)
    await b.setLocalDescription(await b.createAnswer())
    await a.setRemoteDescription(b.localDescription)
    for (const [i, candidates] of queue.entries()) {
      for (const candidate of candidates) await peers[i].addIceCandidate(candidate)
    }
    async function summary(pc) {
      const stats = await pc.getStats()
      const values = [...stats.values()]
      const pair = stats.get(values.find(row => row.type === 'transport')?.selectedCandidatePairId)
      const local = stats.get(pair?.localCandidateId)
      const remote = stats.get(pair?.remoteCandidateId)
      const audioIn = values.find(row => row.type === 'inbound-rtp' && row.kind === 'audio')
      const videoIn = values.find(row => row.type === 'inbound-rtp' && row.kind === 'video')
      return {
        state: pc.connectionState,
        local: local?.candidateType,
        remote: remote?.candidateType,
        transport: local?.relayProtocol,
        packets: audioIn?.packetsReceived ?? 0,
        frames: videoIn?.framesDecoded ?? 0,
      }
    }
    let rows
    for (let i = 0; i < 100; i++) {
      rows = await Promise.all(peers.map(summary))
      if (rows.every(row => row.packets > 10 && row.frames > 10)) break
      await new Promise(resolve => setTimeout(resolve, 150))
    }
    for (const pc of peers) pc.close()
    stream.getTracks().forEach(track => track.stop())
    return rows
  }, servers)
  console.table(result)
  if (!result.every(row => row.state === 'connected' && row.packets > 10 && row.frames > 10 &&
    row.local === 'relay' && row.remote === 'relay' && row.transport === 'tcp')) {
    throw new Error('Expected bidirectional RTP through a TURN/TCP relay with direct UDP unavailable')
  }
} finally {
  await browser.close()
}
