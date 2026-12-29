import { cameraConstraints, cameraError, captureCamera, nextCamera, release, type CameraInput } from './camera.ts'
import { blurAvailable, blurCamera } from './blur.ts'
import { canShare, captureDisplay, DisplayGuard } from './display.ts'
import { validMediaV2, type MediaState, type MediaV2 } from './media.ts'
import type { CallStatus, CameraState, Quality, ReceiveQuality, Savings, Source } from './model.ts'
import { decodedFrames, VideoQuality } from './videoQuality.ts'

export type { MediaState, MediaV2 }
type Remote = MediaState & { source: Source }
type Camera = Awaited<ReturnType<typeof captureCamera>>
type Timer = ReturnType<typeof setTimeout>
type Send = (frame: MediaState | MediaV2 | { type: 'video_frame'; generation: number; elapsed_ms: number }) => void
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
  private remote?: Remote
  private v2 = false
  private peerAvailable = false
  private caller = false
  private seen = new Set<string>()
  private manual: Quality = 'auto'
  private receiver: ReceiveQuality = 'auto'
  private savings: Savings = 'off'
  private saving = false
  private blurred = false
  private effect?: ReturnType<typeof blurCamera>
  private guard?: DisplayGuard
  private display?: Awaited<ReturnType<typeof captureDisplay>>
  private decision?: boolean
  private decisionTimer?: Timer
  private decideBefore = 0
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
  private poll?: () => void
  private lastSample = 0
  private waitingSince = 0
  private waiting = false
  private rendered = false
  private baseline?: Map<string, number>
  private pendingDecision?: string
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
    if (this.closed || this.guard || this.opening || (switching ? !this.camera : !!this.camera) || document.hidden) return false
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
        this.effect?.stop()
        this.effect = undefined
        release(this.camera?.stream)
      }
      const camera = await captureCamera(input, this.quality.captureLimit).catch(async error => {
        if (!previous || !valid()) throw error
        this.patch({ videoNotice: 'Не удалось переключить камеру.' })
        return captureCamera(previous, this.quality.captureLimit)
      })
      if (!valid()) {
        release(camera.stream)
        return false
      }
      this.camera = camera
      this.updateCapture()
      camera.track.onended = () => {
        if (this.camera === camera) this.off('Камера отключена.')
      }
      if (!this.preparePreview()) return false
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

  private get output() {
    return this.guard ? this.display : this.blurred ? this.effect : this.camera
  }

  private preparePreview() {
    const failed = () => this.off('Не удалось размыть фон. Камера выключена. Повторите попытку или отключите размытие.')
    this.effect?.stop()
    this.effect = undefined
    try {
      if (this.blurred && this.camera) this.effect = blurCamera(this.camera.stream, failed)
      this.patch({ localStream: this.output?.stream, front: this.camera?.input.front })
      return true
    } catch {
      failed()
      return false
    }
  }

  blur(enabled: boolean) {
    if (this.closed || this.blurred === enabled) return
    this.blurred = enabled
    this.quality.configure(this.manual, this.receiver, this.saving, !!this.guard, this.blurred)
    this.patch({ blurred: enabled })
    if (!this.camera) return
    if (this.opening) return this.off('Настройка изменена. Включите камеру снова.')
    // End the raw sender track synchronously. A failed or delayed
    // replaceTrack must never resume unprocessed video.
    if (enabled) {
      try {
        const track = this.camera.track.clone()
        release(this.camera.stream)
        this.camera = { ...this.camera, track, stream: new MediaStream([track]) }
        track.onended = () => { if (this.camera?.track === track) this.off('Камера отключена.') }
      } catch { return this.off('Включите камеру снова для размытия фона.') }
    }
    this.updateCapture()
    if (!this.preparePreview()) return
    this.sync()
  }

  setQuality(value: Quality) {
    this.manual = value
    this.updateLimits()
  }

  setSavings(mode: Savings, saving: boolean) {
    this.savings = mode
    this.saving = saving
    this.updateLimits()
  }

  private updateLimits() {
    this.quality.configure(this.manual, this.receiver, this.saving, !!this.guard, this.blurred)
    this.updateCapture()
    const sender = this.channel?.sender
    const track = this.output?.track
    if (track && sender?.track === track) void this.quality.apply(sender, track)
    this.publish()
  }

  // Change hardware capture only for explicit caps and effects. Transient
  // congestion is handled by the encoder without reopening the camera.
  private updateCapture() {
    const camera = this.camera
    const limit = this.quality.captureLimit
    if (!camera || camera.limit === limit || !camera.track.applyConstraints) return
    camera.limit = limit
    void camera.track.applyConstraints(cameraConstraints(limit)).then(() => {
      if (this.camera !== camera || camera.limit !== limit) return
      const sender = this.channel?.sender
      if (sender?.track === camera.track) void this.quality.apply(sender, camera.track)
    }).catch(() => { /* Keep sender limits when the device cannot switch formats. */ })
  }

  share(request = this.guard ? this.request : '') {
    if (this.closed || !this.v2 || !this.peerAvailable || !this.channel || document.hidden || !canShare()) return
    if (this.guard) {
      if (request === this.request && this.consent && !this.display && !this.opening) void this.chooseScreen()
      return
    }
    if (request) return
    if (this.remote?.source === 'screen' && this.decision !== false) return
    this.off()
    this.autoAcceptUntil = 0
    const guard = this.guard = new DisplayGuard()
    void guard.start(() => { if (this.guard === guard) this.secure() })
    this.ask()
    this.updateLimits()
  }

  private async chooseScreen() {
    this.opening = true
    this.publish()
    const id = ++this.captureId
    const valid = () => id === this.captureId && this.guard && this.consent && !this.closed
    try {
      const display = await captureDisplay()
      if (!valid()) return release(display.stream)
      if (!this.guard?.canHide && (document.hidden || document.hasFocus?.() === false)) {
        release(display.stream)
        return this.off('Для показа экрана оставьте SimpleChat на переднем плане.')
      }
      this.opening = false
      this.display = display
      display.track.onended = () => { if (this.display === display) this.off('Показ экрана завершён.') }
      display.track.onmute = () => { if (this.display === display) this.secure() }
      this.patch({ localStream: display.stream, front: false,
        videoNotice: this.guard?.canHide ? undefined : 'Показ остановится при уходе из SimpleChat.' })
      this.sync()
    } catch {
      if (valid()) this.off('Показ экрана отменён или недоступен.')
    }
  }

  secure() {
    if (this.guard) this.off('Показ экрана остановлен.')
  }

  lostFocus() {
    // The native picker itself can take focus. Check again on return.
    if (this.display && !this.guard?.canHide) this.secure()
  }

  peerLeft() {
    if (!this.v2) return
    this.peerAvailable = false
    this.secure()
    if (this.remote?.source === 'screen') this.receive(false)
    this.publish()
  }

  toggle() {
    this.setCamera(!this.guard && !this.camera && !this.opening)
  }

  setCamera(enable: boolean) {
    if (!enable) this.off()
    else if (this.channel && !this.guard) void this.open()
  }

  hide() {
    if (this.guard) {
      if (!this.guard.canHide || !this.display && !this.opening) this.secure()
    } else if (this.camera || this.opening) this.off('Вкладка скрыта. Камера выключена.')
    if (this.remote && this.decision == null) this.receive(false)
  }

  private resetQuality() {
    this.quality = new VideoQuality()
    this.quality.configure(this.manual, this.receiver, this.saving, !!this.guard, this.blurred)
    this.lastSample = 0
  }

  private off(videoNotice?: string) {
    ++this.captureId
    this.opening = this.consent = false
    clearTimeout(this.requestTimer)
    if (this.camera) this.autoAcceptUntil = 0
    this.request = undefined
    this.guard?.close()
    this.guard = undefined
    this.effect?.stop()
    this.effect = undefined
    release(this.display?.stream)
    this.display = undefined
    release(this.camera?.stream)
    this.camera = undefined
    this.resetQuality()
    this.patch({ localStream: undefined, ...(!this.closed && { videoNotice }) })
    this.sync()
  }

  private ask() {
    if (this.request || (!this.camera && !this.guard) || !this.send) return
    this.request = this.uuid().toLowerCase()
    this.requestTimer = setTimeout(() => this.off('Собеседник не ответил на запрос видео.'), timeout)
    if (!this.guard && this.remote?.source === 'camera' && this.decision == null) this.receive(true)
  }

  private get remoteRequest() {
    return this.remote?.request_id ? this.generation + ':' + this.remote.request_id : undefined
  }

  receive(allow: boolean, request = this.remoteRequest) {
    if (!request || request !== this.remoteRequest) return
    if (!this.remote || (this.decision != null && (allow || !this.decision))) return
    // A static screen may only send one frame. Take the baseline before
    // granting access so even a frame decoded before the "on" signal counts.
    if (allow && this.remote.source === 'screen' && this.pc?.getStats) {
      const id = this.remote.request_id!
      if (this.pendingDecision === id) return
      this.pendingDecision = id
      const generation = this.generation
      void this.pc.getStats().catch(() => undefined).then(stats => {
        if (this.pendingDecision !== id || this.generation !== generation || this.remote?.request_id !== id) return
        this.baseline = stats && decodedFrames(stats)
        this.decide(true)
      })
      return
    }
    this.decide(allow)
  }

  private decide(allow: boolean) {
    this.pendingDecision = undefined
    clearTimeout(this.decisionTimer)
    this.decision = allow && Date.now() < this.decideBefore
    this.publish()
  }

  start(generation: number, send: Send, v2 = false, caller = false) {
    this.suspend()
    this.caller = caller
    this.v2 = v2
    this.peerAvailable = true
    this.generation = generation
    this.send = send
    this.ask()
    this.publish()
  }

  connected(pc: RTCPeerConnection, channel: RTCRtpTransceiver, poll?: () => void) {
    this.poll = poll
    this.pc = pc
    this.channel = channel
    const paused = this.quality.paused
    this.resetQuality()
    this.patch({ videoEnabled: true, ...(paused && { videoNotice: undefined }) })
    this.sync()
  }

  remoteState(frame: MediaState | MediaV2) {
    if (frame.generation !== this.generation || !this.send || !this.peerAvailable || this.v2 !== (frame.type === 'media_v2')) return
    const extended = frame.type === 'media_v2'
    if (extended && !validMediaV2(frame)) return
    const state: Remote = extended ? {
      type: 'media', generation: frame.generation, camera: frame.state, source: frame.source,
      request_id: frame.request_id, reply_to: frame.reply_to?.toLowerCase() ?? null,
      receive: frame.receive,
    } : { ...frame, source: 'camera' }
    const screen = state.source === 'screen'
    if (extended && state.request_id) {
      const key = state.request_id.toLowerCase()
      if (key === this.remote?.request_id?.toLowerCase()) {
        if (state.source !== this.remote?.source) return
        state.request_id = this.remote.request_id
      } else {
        if (state.camera !== 'requested' || this.seen.has(key)) return
        this.seen.add(key)
      }
    }
    if (extended && this.receiver !== frame.receive_limit) {
      this.receiver = frame.receive_limit
      this.updateLimits()
    }
    const id = state.camera === 'off' ? undefined : state.request_id
    // The first snapshot may reveal the camera was stopped while signaling
    // was disconnected. That ends the old consent, even for a quick restart.
    const resume = this.resumeViewing
    this.resumeViewing = false
    if (id !== this.remote?.request_id) {
      clearTimeout(this.decisionTimer)
      this.baseline = this.pendingDecision = undefined
      this.decision = undefined
      if (id) {
        this.decideBefore = Date.now() + timeout
        if (screen && this.guard && !this.caller && !this.consent) this.off('Собеседник тоже предлагает показать экран.')
        if (screen && this.guard) this.decision = false
        else if (!screen && (resume || Date.now() < this.autoAcceptUntil || (!!this.request && !this.guard))) this.decision = true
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
      if (!state.receive) return this.off(this.guard ? 'Собеседник отказался от просмотра экрана.' : 'Собеседник предпочёл голосовой звонок.')
      this.consent = true
    }
    this.sync()
  }

  private publish() {
    const camera: CameraState = this.sending ? 'on' : this.consent && this.quality.paused ? 'paused'
      : this.camera || this.opening || this.guard ? 'requested' : 'off'
    const remoteCamera: CameraState = !this.remote ? 'off' : this.decision == null ? 'requested'
      : this.decision && this.remote.camera !== 'requested' ? this.remote.camera : 'off'
    if (remoteCamera === 'on' && !this.waiting && !this.rendered) {
      this.waiting = true
      this.waitingSince = Date.now()
      this.poll?.()
    }
    if (remoteCamera !== 'on') {
      if (this.waiting || this.rendered) this.baseline = undefined
      this.waiting = this.rendered = false
    }
    const source = this.guard ? 'screen' : camera === 'off' ? 'none' : 'camera'
    this.patch({ camera, remoteCamera, source, remoteRequest: this.remoteRequest,
      remoteSource: this.decision === false ? 'none' : this.remote?.source ?? 'none',
      screenRequest: this.guard ? this.request : undefined,
      screenReady: !!this.guard && this.consent && !this.display && !this.opening, mediaV2: this.v2,
      canShare: this.v2 && this.peerAvailable && canShare() && (this.remote?.source !== 'screen' || this.decision === false),
      canBlur: blurAvailable(), blurred: this.blurred, quality: this.manual, savings: this.savings, saving: this.saving,
      qualityReason: this.quality.reason, ...(remoteCamera !== 'on' && { remoteStream: undefined }) })
    if (!this.send) return
    const reply = {
      generation: this.generation,
      request_id: this.request ?? null, receive: this.decision === true,
      reply_to: this.decision == null ? null : this.remote!.request_id,
    }
    const frame: MediaState | MediaV2 = this.v2 ? {
      ...reply, type: 'media_v2', source: this.request ? source : 'none', state: this.request ? camera : 'off',
      receive_limit: this.saving ? '360p' : 'auto',
    } : { ...reply, type: 'media', camera: this.request ? camera : 'off' }
    const key = JSON.stringify(frame)
    if (key === this.sent) return
    this.sent = key
    this.send(frame)
  }

  private sync() {
    const sender = this.channel?.sender
    const track = this.consent && !this.quality.paused ? this.output?.track : undefined
    if (sender && track !== this.attaching) {
      this.attaching = track
      if (track) void this.attach(sender, track)
      else {
        this.sending = false
        this.detach(sender)
      }
    }
    this.publish()
    if (this.consent) this.poll?.()
  }

  private detach(sender: RTCRtpSender) {
    const source = this.output
    void sender.replaceTrack(null).catch(() => {
      // Even if WebRTC cannot detach, do not allow capture to keep feeding
      // a sender while awaiting new consent or prioritizing the microphone.
      if (source && this.output === source && !this.sending) this.off('Камера выключена.')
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

  get sampleInterval() { return this.waiting ? 200 : this.consent ? 2000 : 10_000 }

  sample(stats: RTCStatsReport) {
    const { channel, generation } = this
    if (!channel) return
    const now = Date.now()
    if (stats && this.consent && now - this.lastSample >= 1900) {
      this.lastSample = now
      const paused = this.quality.paused
      const reason = this.quality.reason
      const changed = this.quality.sample(stats)
      if (reason !== this.quality.reason) this.patch({ qualityReason: this.quality.reason })
      if (changed) {
        if (paused !== this.quality.paused) {
          this.patch({ videoNotice: paused ? undefined : weakNetwork })
          this.sync()
        } else if (this.output && channel.sender.track === this.output.track) {
          void this.quality.apply(channel.sender, this.output.track)
        }
      }
    }
    if (this.waiting) {
      // ontrack can precede consent and even the first camera frame. Do
      // not display a frozen frame left over from an earlier transmission.
      const counts = decodedFrames(stats)
      const track = channel.receiver.track
      const elapsed = Math.max(0, now - this.waitingSince)
      const fresh = this.baseline && [...counts].some(([key, count]) => count > (this.baseline!.get(key) ?? 0))
      if (counts.size ? fresh : !track.muted && elapsed > 1500) {
        this.patch({ remoteStream: new MediaStream([track]) })
        this.rendered = true
        this.waiting = false
        if (!this.reported && counts.size) {
          this.reported = true
          this.send?.({ type: 'video_frame', generation, elapsed_ms: Math.min(elapsed, 86_400_000) })
        }
      }
      this.baseline = counts
    }
  }

  // ICE restarts preserve an explicit choice to view a running stream. Both
  // senders must still obtain a fresh acknowledgement in the next generation.
  suspend() {
    clearTimeout(this.requestTimer)
    clearTimeout(this.decisionTimer)
    this.poll = undefined
    this.send = undefined
    this.v2 = false
    this.receiver = 'auto'
    this.seen.clear()
    this.baseline = this.pendingDecision = undefined
    if (this.guard) this.off('Показ экрана остановлен. Для возобновления запросите согласие заново.')
    if (this.attaching && this.channel) this.detach(this.channel.sender)
    this.attaching = this.channel = this.pc = undefined
    this.generation = -1
    this.sent = ''
    this.request = undefined
    this.sending = this.reported = this.consent = false
    this.waiting = this.rendered = false
    this.lastSample = 0
    if (this.decision === true && this.remote?.source === 'camera') this.resumeViewing = true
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
