import type { CallStats, StreamStats } from './model.ts'
import { selectedPair, selectedRoute } from './videoQuality.ts'

type Sample = { at: number; bytes: number; lost?: number; packets?: number }

// Keep only counters, never full reports (which include ICE addresses).
// The same transceiver can change codecs, sources, or SSRC during a call.
export class Statistics {
  private previous = new Map<string, Sample>()
  private sent = 0
  private received = 0

  resetPeer() { this.previous.clear() }

  sample(report: RTCStatsReport, now = Date.now()): CallStats {
    const pair = selectedPair(report)
    const result: CallStats = { route: selectedRoute(report), sent: 0, received: 0 }
    if (pair?.currentRoundTripTime != null) result.rtt = Math.round(pair.currentRoundTripTime * 1000)
    for (const [id, row] of report) {
      const incoming = row.type === 'inbound-rtp'
      if (!incoming && row.type !== 'outbound-rtp') continue
      const kind = row.kind ?? row.mediaType
      if (kind !== 'audio' && kind !== 'video') continue
      const bytes = incoming ? row.bytesReceived : row.bytesSent
      if (!Number.isFinite(bytes) || bytes < 0) continue
      const codec = report.get(row.codecId)?.mimeType?.split('/')[1]
      const key = [id, row.ssrc, row.type, kind].join(':')
      const last = this.previous.get(key)
      const feedback = incoming ? row : report.get(row.remoteId)
      const lost = feedback?.packetsLost
      const packets = incoming ? row.packetsReceived : row.packetsSent
      const track: StreamStats = { codec, width: row.frameWidth, height: row.frameHeight, fps: row.framesPerSecond }
      const elapsed = last && now - last.at
      const delta = last && bytes >= last.bytes ? bytes - last.bytes : bytes
      if (incoming) this.received += delta
      else this.sent += delta
      if (last && elapsed && elapsed > 0 && bytes >= last.bytes) {
        track.kbps = Math.round(8 * delta / elapsed)
        if (last.lost != null && lost >= last.lost && last.packets != null && packets >= last.packets) {
          const missing = lost - last.lost
          const total = packets - last.packets + (incoming ? missing : 0)
          if (total > 0 && missing <= total) track.loss = Math.round(missing * 1000 / total) / 10
        }
      }
      this.previous.set(key, { at: now, bytes, lost, packets })
      const slot = kind === 'audio' ? incoming ? 'audioIn' : 'audioOut' : incoming ? 'videoIn' : 'videoOut'
      if (!result[slot] || (track.kbps ?? 0) > (result[slot]?.kbps ?? 0)) result[slot] = track
    }
    result.sent = this.sent
    result.received = this.received
    return result
  }
}
