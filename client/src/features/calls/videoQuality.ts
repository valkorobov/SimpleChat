import type { Quality } from './model.ts'

// The RTC report stays on the device. Raw candidate rows may contain IP addresses.
export function selectedPair(stats: RTCStatsReport) {
  for (const transport of stats.values()) {
    if (transport.type !== 'transport' || !transport.selectedCandidatePairId) continue
    const pair = stats.get(transport.selectedCandidatePairId)
    if (pair) return pair
  }
}

export function selectedRoute(stats: RTCStatsReport): 'relay' | 'direct' | 'unknown' {
  const pair = selectedPair(stats)
  if (pair) {
    const local = stats.get(pair.localCandidateId)?.candidateType
    const remote = stats.get(pair.remoteCandidateId)?.candidateType
    if (local === 'relay' || remote === 'relay') return 'relay'
    if (local && remote) return 'direct'
  }
  return 'unknown'
}

export function decodedFrames(stats: RTCStatsReport) {
  const counts = new Map<string, number>()
  for (const [id, row] of stats) {
    if (row.type === 'inbound-rtp' && (row.kind ?? row.mediaType) === 'video' &&
      typeof row.framesDecoded === 'number') counts.set(id + ':' + row.ssrc, row.framesDecoded)
  }
  return counts
}

const levels = [
  { height: 720, fps: 30, bitrate: 1_500_000 },
  { height: 480, fps: 24, bitrate: 750_000 },
  { height: 360, fps: 15, bitrate: 360_000 },
]

// Bound the encoder. WebRTC still controls the actual bitrate inside these
// limits. Keep some headroom on a relayed path for audio, RTCP and framing.
export class VideoQuality {
  private level: number
  private bad = 0
  private good = 0
  private readonly relayOnly: boolean
  private relay = false
  private manual: Quality = 'auto'
  private receiver: Quality = 'auto'
  private saving = false
  private screen = false

  constructor(relayOnly = false) {
    this.relayOnly = relayOnly
    this.level = relayOnly ? 1 : 0
  }

  configure(manual: Quality, receiver: Quality, saving: boolean, screen: boolean) {
    this.manual = manual
    this.receiver = receiver
    this.saving = saving
    this.screen = screen
  }

  private get ceiling() {
    const rank = (v: Quality) => v === '360p' ? 2 : v === '480p' ? 1 : 0
    return Math.max(this.saving ? 2 : 0, rank(this.manual), rank(this.receiver))
  }

  get limit() { return levels[Math.max(this.ceiling, this.level)] }
  get paused() { return this.level === levels.length }
  get reason() {
    if (this.paused) return 'Пауза · слабая связь'
    const value = this.limit.height + 'p'
    const note = this.saving ? 'экономия трафика' : this.receiver === value ? 'запрос собеседника'
      : this.manual === value ? 'ваш выбор' : (this.relay || this.relayOnly) && value === '480p' ? 'через TURN'
        : this.level > 0 ? 'слабая связь' : 'авто'
    return value + ' · ' + note
  }

  // Called every two seconds. While paused, old video feedback cannot tell
  // whether the path recovered, so rely on audio and the selected ICE pair.
  sample(stats: RTCStatsReport): boolean {
    const before = this.level
    this.relay = selectedRoute(stats) === 'relay'
    const floor = this.relayOnly || this.relay ? 1 : 0
    const pair = selectedPair(stats)
    let rtt: number = pair?.currentRoundTripTime ?? 0
    let loss = 0
    let measured = pair?.currentRoundTripTime != null
    for (const row of stats.values()) {
      if (row.type !== 'remote-inbound-rtp' || (this.paused && (row.kind ?? row.mediaType) === 'video')) continue
      rtt = Math.max(rtt, row.roundTripTime ?? 0)
      loss = Math.max(loss, row.fractionLost ?? 0)
      measured ||= row.roundTripTime != null || row.fractionLost != null
    }
    const available: number | undefined = pair?.availableOutgoingBitrate
    const poor = loss > .08 || rtt > .65 ||
      (available != null && !this.paused && available < this.limit.bitrate * .55 + 64_000)
    const higher = levels[this.level - 1]
    const good = measured && loss < .03 && rtt < .4 &&
      (this.paused || available == null || !higher || available > higher.bitrate * .85)
    this.bad = poor ? this.bad + 1 : 0
    this.good = good && !poor ? this.good + 1 : 0
    if (this.bad >= 3 && !this.paused) this.level = Math.max(this.level, this.ceiling) + 1
    else if (this.good >= 5 && this.level > floor) --this.level
    this.level = Math.max(floor, this.level)
    if (this.level === before) return false
    this.bad = this.good = 0
    return true
  }

  async apply(sender: RTCRtpSender, track: MediaStreamTrack) {
    if (this.paused) return
    const { height, bitrate } = this.limit
    const fps = this.screen ? (height === 720 ? 15 : height === 480 ? 10 : 6) : this.limit.fps
    const settings = track.getSettings()
    const size = this.screen ? Math.max(settings.height ?? 0, settings.width ?? 0)
      : Math.min(settings.height ?? height, settings.width ?? height)
    const target = this.screen ? height === 360 ? 854 : 1280 : height
    try {
      const parameters = sender.getParameters()
      if (parameters.encodings.length === 0) return
      Object.assign(parameters.encodings[0], {
        maxBitrate: bitrate, maxFramerate: fps, scaleResolutionDownBy: Math.max(1, size / target),
      })
      await sender.setParameters(parameters)
    } catch {
      // Some engines only support limits on capture. Failure here should
      // leave WebRTC congestion control and the voice call intact.
      if (sender.track === track) {
        await track.applyConstraints(this.screen
          ? { width: { max: target }, height: { max: target }, frameRate: { max: fps } }
          : { height: { ideal: height }, frameRate: { max: fps } }).catch(() => {})
      }
    }
  }
}
