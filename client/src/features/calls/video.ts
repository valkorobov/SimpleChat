import { cameraError, captureCamera, nextCamera, release, type CameraInput } from './camera.ts'
import type { CallStatus, CameraState } from './model.ts'
import { decodedFrames, VideoQuality } from './videoQuality.ts'

export type MediaState = {
  type: 'media'
  generation: number
  camera: CameraState
  request_id: string | null
  reply_to: string | null
  receive: boolean
}

type Camera = Awaited<ReturnType<typeof captureCamera>>
type Timer = ReturnType<typeof setTimeout>
type Send = (frame: MediaState | { type: 'video_frame'; generation: number; elapsed_ms: number }) => void
const timeout = 20_000
const weakNetwork = 'Видео приостановлено из-за слабой связи.'

// A camera can be open for local preview before either party agrees to
// transmit. Only a reply for the current request may attach it to the sender.
export class CallVideo {
  private readonly uuid: () => string
  private readonly patch: (changes: Partial<CallStatus>) => void
  private camera?: Camera
  private opening = false
  private captureId = 0
  private request?: string
  private consent = false
  private requestTimer?: Timer
  private remote?: MediaState
  private decision?: boolean
  private decisionTimer?: Timer
  private autoAcceptUntil = 0
  private resumeViewing = false
  private generation = -1
  private send?: Send
  private sent = ''
  private pc?: RTCPeerConnection
  private channel?: RTCRtpTransceiver
  private attaching?: MediaStreamTrack
  private sending = false
  private quality = new VideoQuality()
  private poll?: Timer
  private lastSample = 0
  private waitingSince = 0
  private waiting = false
  private rendered = false
  private baseline?: number
  private reported = false
  private closed = false

  constructor(uuid: () => string, patch: (changes: Partial<CallStatus>) => void) {
    this.uuid = uuid
    this.patch = patch
  }

  accepted(video: boolean, incoming: boolean) {
    if (video) {
      this.autoAcceptUntil = Date.now() + timeout
      if (incoming) void this.open()
    } else if (this.camera) {
      this.off('Собеседник ответил голосом.')
    }
  }

  async open(switching = false): Promise<boolean> {
    if (this.closed || this.opening || (switching ? !this.camera : !!this.camera) || document.hidden) return false
    this.opening = true
    const id = ++this.captureId
    const valid = () => id === this.captureId && !document.hidden
    this.patch({ videoNotice: undefined })
    this.publish()
    try {
      const previous = this.camera?.input
      let input: CameraInput | undefined
      if (previous) {
        input = await nextCamera(previous)
        if (!valid()) return false
        if (!input) {
          this.patch({ videoNotice: 'Другой камеры нет.' })
          return false
        }
        // Mobile browsers often cannot open both cameras at the same time.
        release(this.camera?.stream)
      }
      const camera = await captureCamera(input).catch(async error => {
        if (!previous || !valid()) throw error
        this.patch({ videoNotice: 'Не удалось переключить камеру.' })
        return captureCamera(previous)
      })
      if (!valid()) {
        release(camera.stream)
        return false
      }
      this.camera = camera
      camera.track.onended = () => {
        if (this.camera === camera) this.off('Камера отключена.')
      }
      this.patch({ localStream: camera.stream, front: camera.input.front })
      this.ask()
      this.sync()
      return true
    } catch (error) {
      if (valid()) this.off(cameraError(error))
      return false
    } finally {
      if (id === this.captureId) this.opening = false
    }
  }

  toggle() {
    if (this.camera || this.opening) this.off()
    else if (this.channel) void this.open()
  }

  hide() {
    if (this.camera || this.opening) this.off('Вкладка скрыта. Камера выключена.')
    if (this.remote && this.decision == null) this.receive(false)
  }

  private resetQuality() {
    this.quality = new VideoQuality(this.pc?.getConfiguration?.().iceTransportPolicy === 'relay')
    this.lastSample = 0
  }

  private off(videoNotice?: string) {
    ++this.captureId
    this.opening = this.consent = false
    clearTimeout(this.requestTimer)
    if (this.camera) this.autoAcceptUntil = 0
    this.request = undefined
    release(this.camera?.stream)
    this.camera = undefined
    this.resetQuality()
    this.patch({ localStream: undefined, ...(!this.closed && { videoNotice }) })
    this.sync()
  }

  private ask() {
    if (this.request || !this.camera || !this.send) return
    this.request = this.uuid().toLowerCase()
    this.requestTimer = setTimeout(() => this.off('Собеседник не ответил на запрос видео.'), timeout)
    if (this.remote && this.decision == null) this.receive(true)
  }

  receive(allow: boolean) {
    if (!this.remote || this.decision != null) return
    clearTimeout(this.decisionTimer)
    this.decision = allow
    this.publish()
  }

  start(generation: number, send: Send) {
    this.suspend()
    this.generation = generation
    this.send = send
    this.ask()
    this.publish()
  }

  connected(pc: RTCPeerConnection, channel: RTCRtpTransceiver) {
    this.pc = pc
    this.channel = channel
    const paused = this.quality.paused
    this.resetQuality()
    this.patch({ videoEnabled: true, ...(paused && { videoNotice: undefined }) })
    this.sync()
  }

  remoteState(state: MediaState) {
    if (state.generation !== this.generation || !this.send) return
    const id = state.camera === 'off' ? undefined : state.request_id
    // The first snapshot may reveal the camera was stopped while signaling
    // was disconnected. That ends the old consent, even for a quick restart.
    const resume = this.resumeViewing
    this.resumeViewing = false
    if (id !== this.remote?.request_id) {
      clearTimeout(this.decisionTimer)
      this.decision = undefined
      if (id) {
        if (resume || Date.now() < this.autoAcceptUntil || this.request) this.decision = true
        else if (document.hidden) this.decision = false
        else this.decisionTimer = setTimeout(() => this.receive(false), timeout)
        this.autoAcceptUntil = 0
      }
      this.rendered = this.waiting = false
      this.patch({ remoteStream: undefined })
    }
    this.remote = id ? state : undefined
    if (this.request && state.reply_to === this.request) {
      clearTimeout(this.requestTimer)
      if (!state.receive) return this.off('Собеседник предпочёл голосовой звонок.')
      this.consent = true
    }
    this.sync()
  }

  private publish() {
    const camera: CameraState = this.sending ? 'on' : this.consent && this.quality.paused ? 'paused'
      : this.camera || this.opening ? 'requested' : 'off'
    const remoteCamera: CameraState = !this.remote ? 'off' : this.decision == null ? 'requested'
      : this.decision && this.remote.camera !== 'requested' ? this.remote.camera : 'off'
    if (remoteCamera === 'on' && !this.waiting && !this.rendered) {
      this.waiting = true
      this.waitingSince = Date.now()
      this.baseline = undefined
      this.monitor(0)
    }
    if (remoteCamera !== 'on') this.waiting = this.rendered = false
    this.patch({ camera, remoteCamera, ...(remoteCamera !== 'on' && { remoteStream: undefined }) })
    if (!this.send) return
    const frame: MediaState = {
      type: 'media', generation: this.generation, camera: this.request ? camera : 'off',
      request_id: this.request ?? null, receive: this.decision === true,
      reply_to: this.decision == null ? null : this.remote!.request_id,
    }
    const key = JSON.stringify(frame)
    if (key === this.sent) return
    this.sent = key
    this.send(frame)
  }

  private sync() {
    const sender = this.channel?.sender
    const track = this.consent && !this.quality.paused ? this.camera?.track : undefined
    if (sender && track !== this.attaching) {
      this.attaching = track
      if (track) void this.attach(sender, track)
      else {
        this.sending = false
        this.detach(sender)
      }
    }
    this.publish()
    if (!this.poll && (this.waiting || this.consent)) this.monitor(0)
  }

  private detach(sender: RTCRtpSender) {
    const source = this.camera
    void sender.replaceTrack(null).catch(() => {
      // Even if WebRTC cannot detach, do not allow capture to keep feeding
      // a sender while awaiting new consent or prioritizing the microphone.
      if (source && this.camera === source && !this.sending) this.off('Камера выключена.')
    })
  }

  private async attach(sender: RTCRtpSender, track: MediaStreamTrack) {
    const generation = this.generation
    const valid = () => generation === this.generation && this.attaching === track && this.channel?.sender === sender
    try {
      try {
        await sender.replaceTrack(track)
      } catch {
        if (!valid()) return
        await track.applyConstraints({ width: { max: 640 }, height: { max: 360 }, frameRate: { max: 15 } })
        if (!valid()) return
        await sender.replaceTrack(track)
      }
      if (!valid()) return
      await this.quality.apply(sender, track)
      if (!valid()) return
      this.sending = true
      this.publish()
    } catch {
      if (valid()) this.off('Не удалось передать видео. Звонок продолжается.')
    }
  }

  private monitor(delay: number) {
    clearTimeout(this.poll)
    const pc = this.pc
    const channel = this.channel
    if (!pc || !channel) return
    const generation = this.generation
    const timer = this.poll = setTimeout(async () => {
      const stats = await pc.getStats().catch(() => undefined)
      if (this.poll !== timer || pc !== this.pc || this.generation !== generation) return
      const now = Date.now()
      if (stats && this.consent && now - this.lastSample >= 1900) {
        this.lastSample = now
        const paused = this.quality.paused
        if (this.quality.sample(stats)) {
          if (paused !== this.quality.paused) {
            this.patch({ videoNotice: paused ? undefined : weakNetwork })
            this.sync()
          } else if (this.camera && channel.sender.track === this.camera.track) {
            void this.quality.apply(channel.sender, this.camera.track)
          }
        }
      }
      if (this.waiting) {
        // ontrack can precede consent and even the first camera frame. Do
        // not display a frozen frame left over from an earlier transmission.
        const count = stats && decodedFrames(stats)
        const track = channel.receiver.track
        const elapsed = Math.max(0, now - this.waitingSince)
        if (count != null ? count > (this.baseline ?? count) : !track.muted && elapsed > 1500) {
          this.patch({ remoteStream: new MediaStream([track]) })
          this.rendered = true
          this.waiting = false
          if (!this.reported && count != null) {
            this.reported = true
            this.send?.({ type: 'video_frame', generation, elapsed_ms: Math.min(elapsed, 86_400_000) })
          }
        }
        this.baseline = count
      }
      this.poll = undefined
      if (this.waiting || this.consent) this.monitor(this.waiting ? 200 : 2000)
    }, delay)
  }

  // ICE restarts preserve an explicit choice to view a running stream. Both
  // senders must still obtain a fresh acknowledgement in the next generation.
  suspend() {
    clearTimeout(this.requestTimer)
    clearTimeout(this.decisionTimer)
    clearTimeout(this.poll)
    this.poll = undefined
    if (this.attaching && this.channel) this.detach(this.channel.sender)
    this.attaching = this.channel = this.pc = undefined
    this.generation = -1
    this.sent = ''
    this.send = this.request = undefined
    this.sending = this.reported = this.consent = false
    this.waiting = this.rendered = false
    this.lastSample = 0
    if (this.decision === true) this.resumeViewing = true
    this.remote = this.decision = undefined
    this.publish()
  }

  disable() {
    if (this.closed) return
    const notice = this.opening || this.camera ? 'Видео недоступно. Звонок продолжается голосом.' : undefined
    this.close()
    this.patch({ videoEnabled: false, ...(notice && { videoNotice: notice }) })
  }

  close() {
    if (this.closed) return
    this.closed = true
    this.suspend()
    this.off()
  }
}
