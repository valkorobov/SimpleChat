import { ApiError } from '../../api/transport/http.ts'
import type { CallAPI, CallStats, Ticket } from './model.ts'
import type { CallVideo, MediaState, MediaV2 } from './video.ts'
import { Statistics } from './statistics.ts'
import { selectedRoute } from './videoQuality.ts'

export { selectedRoute }

type Events = {
  status: (connected: boolean) => void
  playback: (blocked: boolean) => void
  ended: (failure: boolean) => void
  stats?: (stats?: CallStats) => void
}

type Signal =
  | MediaState | MediaV2
  | { type: 'peer_left'; generation: number }
  | { type: 'start'; generation: number; media_version?: number }
  | { type: 'offer' | 'answer'; generation: number; sdp: string }
  | { type: 'ice'; generation: number; candidate: string; sdpMid: string | null; sdpMLineIndex: number | null }

function configuration(ticket: Ticket): RTCConfiguration {
  return {
    iceTransportPolicy: ticket.relay_only ? 'relay' : 'all',
    iceServers: ticket.ice_servers.map(server => ({
      urls: server.urls, username: server.username ?? undefined, credential: server.credential ?? undefined,
    })),
  }
}

function preferH264(channel: RTCRtpTransceiver) {
  try {
    const codecs = RTCRtpReceiver.getCapabilities('video')?.codecs
    const h264 = (codec: RTCRtpCodec) => Number(codec.mimeType.toLowerCase() === 'video/h264')
    if (codecs) channel.setCodecPreferences([...codecs].sort((a, b) => h264(b) - h264(a)))
  } catch { /* Older WebKit versions use the engine's codec order. */ }
}

// The call controller owns the local stream. This object owns its single
// peer, the remote player, and the short-lived signaling channel.
export class VoicePeer {
  private socket?: WebSocket
  private pc?: RTCPeerConnection
  private audio = new Audio()
  private controller = new AbortController()
  private refreshTurnAt = Infinity
  private generation = -1
  private reported = -1
  private candidates: RTCIceCandidateInit[] = []
  private remoteReady = false
  private timers = new Map<string, ReturnType<typeof setTimeout>>()
  private established = false
  private legacy = false
  private stats = new Statistics()
  private inspecting = false
  private lastReport = 0
  private sampling = false

  private readonly api: CallAPI
  private readonly id: string
  private readonly caller: boolean
  private readonly stream: MediaStream
  private readonly events: Events
  private video?: CallVideo
  private channel?: RTCRtpTransceiver

  constructor(api: CallAPI, id: string, caller: boolean, stream: MediaStream, events: Events, video?: CallVideo) {
    this.api = api
    this.id = id
    this.caller = caller
    this.stream = stream
    this.events = events
    this.video = video
  }

  private cancel(key: string) {
    clearTimeout(this.timers.get(key))
    this.timers.delete(key)
  }

  private after(key: string, ms: number, fn: () => void) {
    this.cancel(key)
    this.timers.set(key, setTimeout(() => { this.timers.delete(key); fn() }, ms))
  }

  start() {
    this.after('connection', 25_000, () => this.events.ended(true))
    void this.open()
  }

  private emit(value: object) {
    const ws = this.socket
    if (ws?.readyState === WebSocket.OPEN) ws.send(JSON.stringify(value))
  }

  private configure(ticket: Ticket) {
    const config = configuration(ticket)
    if (this.pc) this.pc.setConfiguration(config)
    else this.attach(config)
    const turn = ticket.ice_servers.some(server => server.urls.some(url => /^turns?:/i.test(url)))
    this.refreshTurnAt = turn ? Date.now() + 50 * 60_000 : Infinity
  }

  private async open() {
    const { signal } = this.controller
    try {
      const ticket = await this.api.ticket(this.id, signal)
      if (signal.aborted) return
      if (!ticket.video_enabled) this.disableVideo()
      this.configure(ticket)
      const extended = this.video && !this.legacy
      const ws = new WebSocket(location.origin.replace(/^http/, 'ws') + '/v1/calls/signal' + (extended ? '?media=2' : ''))
      let accepted = false
      this.socket = ws
      this.generation = -1
      // SDP changes are asynchronous. Serialize them with candidate delivery
      // and reject late events from a channel replaced during a network change.
      let work = Promise.resolve()
      this.after('ping', 8000, () => {
        if (extended && !accepted) this.legacy = true
        this.retry()
      })
      ws.onopen = () => { if (ws === this.socket) this.emit({ ticket: ticket.ticket }) }
      ws.onmessage = event => {
        if (ws !== this.socket) return
        try {
          const message = JSON.parse(event.data)
          accepted = true
          if (message.type === 'ended') return this.events.ended(false)
          if (message.type === 'ping' || message.type === 'ready') {
            if (message.type === 'ping') this.emit({ type: 'pong' })
            this.after('ping', 13_000, () => this.retry())
            return
          }
          work = work.then(() => ws === this.socket ? this.receive(ws, message) : undefined)
            .catch(() => {
              if (ws !== this.socket) return
              if (this.video && !this.established && this.pc &&
                ['start', 'offer', 'answer'].includes(message.type)) {
                // Retry a failed initial SDP exchange once, with audio only.
                this.disableVideo()
                this.replacePeer(this.pc)
                this.emit({ type: 'restart', generation: this.generation })
              } else this.events.ended(true)
            })
        } catch { this.events.ended(true) }
      }
      ws.onerror = ws.onclose = () => {
        if (ws !== this.socket) return
        if (extended && !accepted) this.legacy = true
        this.retry()
      }
    } catch (reason) {
      if (signal.aborted) return
      if (reason instanceof ApiError && [401, 403, 404, 409].includes(reason.status)) this.events.ended(false)
      else this.retry()
    }
  }

  private retry() {
    this.closeSocket()
    this.events.status(false)
    if (!this.timers.has('signaling')) this.after('signaling', 12_000, () => this.events.ended(true))
    this.after('retry', 850, () => void this.open())
  }

  private reportConnection() {
    const { pc, generation } = this
    if (!pc || generation < 0 || !this.remoteReady || pc.connectionState !== 'connected' ||
      this.reported === generation) return
    this.reported = generation
    void pc.getStats().then(selectedRoute).catch(() => 'unknown').then(route => {
      if (this.pc === pc && generation === this.generation) this.emit({ type: 'connected', generation, route })
    })
  }

  private disableVideo() {
    this.video?.disable()
    this.video = undefined
    this.channel = undefined
  }

  private replacePeer(pc: RTCPeerConnection) {
    const config = pc.getConfiguration()
    pc.close()
    this.channel = undefined
    this.remoteReady = false
    this.attach(config)
  }

  private attach(config: RTCConfiguration) {
    this.stats.resetPeer()
    const pc = new RTCPeerConnection(config)
    this.pc = pc
    for (const track of this.stream.getAudioTracks()) pc.addTrack(track, this.stream)
    if (this.video && this.caller) {
      try {
        this.channel = pc.addTransceiver('video', { direction: 'sendrecv' })
        preferH264(this.channel)
      } catch { this.disableVideo() }
    }
    pc.ontrack = ({ track }) => {
      if (pc !== this.pc || track.kind !== 'audio') return
      this.audio.srcObject = new MediaStream([track])
      this.play()
    }
    pc.onicecandidate = ({ candidate }) => {
      if (pc !== this.pc || !candidate?.candidate || this.generation < 0) return
      this.emit({ type: 'ice', generation: this.generation, candidate: candidate.candidate,
        sdpMid: candidate.sdpMid, sdpMLineIndex: candidate.sdpMLineIndex })
    }
    pc.onconnectionstatechange = () => {
      if (pc !== this.pc) return
      if (pc.connectionState === 'connected') {
        this.established = true
        this.cancel('connection')
        this.cancel('restart')
        if (!this.timers.has('signaling')) this.events.status(true)
        this.reportConnection()
        this.poll()
      } else if (pc.connectionState === 'failed' || pc.connectionState === 'disconnected') {
        this.video?.secure()
        this.events.status(false)
        if (!this.timers.has('connection')) this.after('connection', 12_000, () => this.events.ended(true))
        this.after('restart', pc.connectionState === 'failed' ? 0 : 1500, () => {
          if (this.generation >= 0) this.emit({ type: 'restart', generation: this.generation })
        })
      }
    }
  }

  private async receive(ws: WebSocket, message: Signal) {
    const pc = this.pc
    const { type, generation } = message
    if (!pc || !Number.isSafeInteger(generation)) return
    if (type === 'start') {
      if (generation <= this.generation) return
      this.cancel('signaling')
      this.generation = generation
      this.remoteReady = false
      this.candidates = []
      this.video?.start(generation, frame => this.emit(frame), message.media_version === 2 && !this.legacy, this.caller)
      // The other side can reconnect while this socket stays open longer
      // than coturn's one-hour credentials. Refresh before gathering ICE.
      // The unused, single-use socket ticket expires in Redis after 15s.
      if (Date.now() >= this.refreshTurnAt) {
        try {
          const ticket = await this.api.ticket(this.id, this.controller.signal)
          if (ws !== this.socket) return
          this.configure(ticket)
        } catch (reason) {
          if (ws !== this.socket) return
          if (reason instanceof ApiError && [401, 403, 404, 409].includes(reason.status)) {
            return this.events.ended(false)
          }
          // A temporary ticket failure need not interrupt a viable direct path.
        }
      }
      if (pc.connectionState === 'connected') this.events.status(true)
      if (!this.caller) {
        // A caller retrying initial setup may offer audio only. A peer with
        // the first answer already applied cannot drop a negotiated m-line.
        if (this.channel && !this.established) this.replacePeer(pc)
        return
      }
      if (pc.signalingState !== 'stable') await pc.setLocalDescription({ type: 'rollback' })
      const offer = await pc.createOffer({ iceRestart: this.established || !!pc.localDescription })
      if (ws !== this.socket) return
      await pc.setLocalDescription(offer)
      if (ws === this.socket) this.emit({ type: 'offer', generation, sdp: offer.sdp })
      return
    }
    if (generation !== this.generation || generation < 0) return
    if (type === 'peer_left') return this.video?.peerLeft()
    if (type === 'media' || type === 'media_v2') {
      this.video?.remoteState(message)
      return
    }
    if (message.type === 'ice') {
      const candidate = { candidate: message.candidate, sdpMid: message.sdpMid, sdpMLineIndex: message.sdpMLineIndex }
      if (this.remoteReady) await pc.addIceCandidate(candidate)
      else if (this.candidates.length < 128) this.candidates.push(candidate)
      return
    }
    if (type !== (this.caller ? 'answer' : 'offer') || this.remoteReady) return
    await pc.setRemoteDescription({ type, sdp: message.sdp })
    if (ws !== this.socket) return
    this.remoteReady = true
    for (const candidate of this.candidates.splice(0)) await pc.addIceCandidate(candidate)
    if (type === 'offer' && ws === this.socket) {
      // Reuse the offered m-line. Adding a transceiver on both peers can
      // otherwise negotiate a second, unusable video section.
      const channel = pc.getTransceivers?.().find(item => item.receiver.track.kind === 'video')
      if (channel) {
        channel.direction = this.video ? 'sendrecv' : 'inactive'
        if (this.video) {
          this.channel = channel
          preferH264(channel)
        }
      }
      const answer = await pc.createAnswer()
      await pc.setLocalDescription(answer)
      if (ws === this.socket) this.emit({ type: 'answer', generation, sdp: answer.sdp })
    }
    if (ws !== this.socket) return
    if (this.video && this.channel?.currentDirection === 'sendrecv') this.video.connected(pc, this.channel, this.poll)
    else this.disableVideo()
    this.reportConnection()
  }

  play() {
    void this.audio.play().then(() => {
      if (this.pc) this.events.playback(false)
    }).catch(() => {
      if (this.pc) this.events.playback(true)
    })
  }

  diagnostics(enabled: boolean) {
    this.inspecting = enabled
    if (enabled) {
      this.lastReport = 0
      this.poll()
    } else this.events.stats?.()
  }

  // Fast samples only while awaiting the first decoded frame. Use a single
  // slower interval for adaptation and the connection sheet, including audio.
  private poll = () => {
    if (!this.pc || this.sampling) return
    this.after('stats', 0, () => void this.sample())
  }

  private async sample() {
    const pc = this.pc
    if (!pc || this.sampling) return
    this.sampling = true
    const stats = await pc.getStats().catch(() => undefined)
    this.sampling = false
    if (!this.pc) return
    if (this.pc !== pc) return this.poll()
    if (stats) {
      this.video?.sample(stats)
      const now = Date.now()
      if (now - this.lastReport >= 1900) {
        this.lastReport = now
        const snapshot = this.stats.sample(stats, now)
        if (this.inspecting) this.events.stats?.(snapshot)
      }
    }
    const interval = Math.min(this.video?.sampleInterval ?? 10_000, this.inspecting ? 2000 : 10_000)
    this.after('stats', interval, () => void this.sample())
  }

  private closeSocket() {
    this.cancel('ping')
    const previous = this.socket
    this.socket = undefined
    this.video?.suspend()
    previous?.close()
  }

  close() {
    this.controller.abort()
    this.video?.close()
    this.video = undefined
    this.closeSocket()
    for (const timer of this.timers.values()) clearTimeout(timer)
    this.timers.clear()
    const previous = this.pc
    this.pc = undefined
    previous?.close()
    this.audio.pause()
    this.audio.srcObject = null
  }
}
