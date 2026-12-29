import type { Quality, ReceiveQuality } from './model.ts'
import { qualityIndex, videoLevels as levels, type VideoLevel } from './videoLimits.ts'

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

// Treat landscape and portrait sources alike. Never enlarge a small window
// or crop the sides of an ultrawide desktop to fit a 16:9 encoder profile.
function dimensions(level: VideoLevel, screen: boolean) {
  const long = screen ? level.screenWidth : level.width
  const short = screen && level.height <= 480 ? long : level.height
  return { long, short, fps: screen ? level.screenFps : level.fps }
}

function scale(settings: MediaTrackSettings, long: number, short: number) {
  const { width = 0, height = 0 } = settings
  return Math.max(1, Math.max(height, width) / long, Math.min(height, width) / short)
}

// P2P uses one encoding. Direct and relayed routes share the same ceilings.
// WebRTC controls actual throughput and can also reduce resolution on its own.
export class VideoQuality {
  private level = 0
  private bad = 0
  private good = 0
  private manual: Quality = 'auto'
  private receiver: ReceiveQuality = 'auto'
  private saving = false
  private screen = false
  private blur = false
  private settings: MediaTrackSettings = {}

  configure(manual: Quality, receiver: ReceiveQuality, saving: boolean, screen: boolean, blur = false) {
    this.manual = manual
    this.receiver = receiver
    this.saving = saving
    this.screen = screen
    this.blur = blur && !screen
  }

  private get ceiling() {
    return Math.max(this.saving ? qualityIndex['360p'] : 0, this.blur ? qualityIndex['720p'] : 0,
      qualityIndex[this.manual], qualityIndex[this.receiver])
  }

  get captureLimit() { return levels[this.ceiling] }
  get limit() { return levels[Math.max(this.ceiling, this.level)] }
  get paused() { return this.level === levels.length }
  get reason() {
    if (this.paused) return 'Пауза · слабая связь'
    const value = this.limit.height + 'p'
    const note = this.level > this.ceiling ? 'слабая связь' : this.saving ? 'экономия трафика'
      : this.receiver === value ? 'запрос собеседника' : this.manual === value ? 'ваш выбор'
        : this.blur ? 'размытие фона' : 'авто'
    return value + ' · ' + note
  }

  // A 720p webcam does not require the bandwidth of a 4K/120 source. Use
  // pixel throughput to adjust the congestion threshold, not the sender cap.
  private demand(level: VideoLevel) {
    const { width, height, frameRate } = this.settings
    if (!width || !height) return level.bitrate
    const { long, short, fps } = dimensions(level, this.screen)
    const pixels = width * height / scale(this.settings, long, short) ** 2
    const fraction = Math.min(1, pixels / (level.width * level.height)) * Math.min(1, (frameRate || fps) / fps)
    return Math.max(levels[qualityIndex['360p']].bitrate, level.bitrate * fraction)
  }

  // Called every two seconds. While paused, old video feedback cannot tell
  // whether the path recovered, so rely on audio and the selected ICE pair.
  sample(stats: RTCStatsReport): boolean {
    const before = this.level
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
    const insufficient = (profile: VideoLevel) => available != null && available < this.demand(profile) * .55 + 64_000
    const poor = loss > .08 || rtt > .65 || (!this.paused && insufficient(this.limit))
    const higher = levels[Math.max(this.ceiling, this.level - 1)]
    const good = measured && loss < .03 && rtt < .4 &&
      (this.paused ? !insufficient(higher) : available == null || this.level <= this.ceiling ||
        available > this.demand(higher) * .85)
    this.bad = poor ? this.bad + 1 : 0
    this.good = good && !poor ? this.good + 1 : 0
    if (this.bad >= 3 && !this.paused) {
      this.level = Math.max(this.level, this.ceiling) + 1
      // Do not wait another 6 seconds at each intermediate resolution if
      // the entire link has already fallen below that profile's threshold.
      while (this.level < levels.length - 1 && insufficient(this.limit)) ++this.level
    } else if (this.good >= 5 && this.level > 0) {
      this.level = this.level > this.ceiling + 1 ? this.level - 1 : 0
    }
    if (this.level === before) return false
    this.bad = this.good = 0
    return true
  }

  async apply(sender: RTCRtpSender, track: MediaStreamTrack) {
    if (this.paused) return
    const { bitrate } = this.limit
    const { long, short, fps } = dimensions(this.limit, this.screen)
    const settings = this.settings = track.getSettings()
    const factor = scale(settings, long, short)
    try {
      const parameters = sender.getParameters()
      if (parameters.encodings.length) {
        Object.assign(parameters.encodings[0], {
          maxBitrate: bitrate, maxFramerate: fps, scaleResolutionDownBy: factor,
        })
        await sender.setParameters(parameters)
        return
      }
    } catch { /* Older engines can still constrain capture. */ }
    if (sender.track === track && track.applyConstraints) {
      const portrait = (settings.height ?? 0) > (settings.width ?? 0)
      await track.applyConstraints({
        width: { max: portrait ? short : long }, height: { max: portrait ? long : short },
        frameRate: { max: fps },
      }).catch(() => {})
    }
  }
}
