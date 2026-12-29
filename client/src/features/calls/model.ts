import type { Chat } from '../../api/chat'
import type { components } from '../../api/generated/schema'
import { ApiError, type Transport } from '../../api/transport/http.ts'

type Schema = components['schemas']
export type Call = Schema['CallView']
export type Ticket = Schema['CallTicket']
export type VoipRegistration = Schema['VoIPRegistration']
export type CameraState = 'off' | 'requested' | 'on' | 'paused'
export type Source = 'none' | 'camera' | 'screen'
export type ReceiveQuality = 'auto' | '480p' | '360p'
export type Quality = ReceiveQuality | '1440p' | '1080p' | '720p'
export type Savings = 'off' | 'mobile' | 'always'
export type StreamStats = {
  codec?: string; width?: number; height?: number; fps?: number; kbps?: number; loss?: number
}
export type CallStats = {
  route: 'direct' | 'relay' | 'unknown'
  rtt?: number
  sent: number
  received: number
  audioIn?: StreamStats
  audioOut?: StreamStats
  videoIn?: StreamStats
  videoOut?: StreamStats
}

export type CallStatus = {
  callId?: string
  title: string
  chatId?: string
  phase: 'permission' | 'incoming' | 'ringing' | 'connecting' | 'active' | 'reconnecting'
  muted: boolean
  connectedAt: number | null
  speaker?: boolean
  playbackBlocked?: boolean
  requestedVideo?: boolean
  videoEnabled?: boolean
  camera?: CameraState
  remoteCamera?: CameraState
  source?: Source
  remoteSource?: Source
  remoteRequest?: string
  mediaV2?: boolean
  screenReady?: boolean
  screenRequest?: string
  canShare?: boolean
  canPip?: boolean
  pipActive?: boolean
  canBlur?: boolean
  blurred?: boolean
  quality?: Quality
  qualityReason?: string
  savings?: Savings
  saving?: boolean
  stats?: CallStats
  front?: boolean
  localStream?: MediaStream
  remoteStream?: MediaStream
  videoNotice?: string
  audioFallback?: boolean
}

export type DeviceStatus = 'disabled' | 'checking' | 'enabled' | 'foreground' | 'blocked' | 'failed'
export type CallState = {
  call?: CallStatus
  notice?: string
  device?: DeviceStatus
}

export type Calls = {
  start(): () => void
  refresh(): void
  openIncoming?(id: string, signal: AbortSignal, valid: () => Promise<boolean>): Promise<boolean | undefined>
  presented?(id: string): void
  dial(chat: Chat, video?: boolean): void
  answer(video?: boolean): void
  camera(enable: boolean): void
  flip(): void
  receive(allow: boolean, request: string): void
  quality(value: Quality): void
  savings(value: Savings): void
  getSavings(): Savings
  mobileAvailable(): boolean
  diagnostics(enabled: boolean): void
  share(request?: string): void
  secure(): void
  blur(enabled: boolean): void
  getBlur(): boolean
  getCanBlur(): boolean
  pip?(enabled: boolean): void
  audioOnly?(): void
  mute(): void
  end(): void
  play?(): void
  speaker?(): void
  configure?(enabled: boolean): void
}

export function callable(chat: Chat) {
  return chat.kind === 'direct' && !chat.blocked && !chat.hidden && chat.last_event_seq !== '0'
}

export function callError(reason: unknown) {
  if (reason instanceof ApiError) {
    if (reason.code === 'call_busy') return 'Линия занята. Попробуйте позже.'
    if (reason.code === 'call_gone') return 'Звонок завершён.'
    if (reason.status === 429) return 'Слишком много звонков. Попробуйте позже.'
    if (reason.status === 0) return 'Проверьте подключение к интернету.'
  }
  return 'Не удалось соединиться. Попробуйте ещё раз.'
}

export function duration(seconds: number) {
  const part = (n: number) => String(n).padStart(2, '0')
  const s = Math.max(0, Math.floor(seconds))
  return part(Math.floor(s / 60)) + ':' + part(s % 60)
}

// An endpoint belongs to a single live browser tab or a registered iOS
// installation. Never include it in URLs or persist it in browser storage.
export class CallAPI {
  private readonly api: Pick<Transport, 'request'>
  private readonly sessionId: string
  private readonly endpoint: () => string
  private readonly uuid: () => string
  private readonly supportsVideo: boolean

  constructor(api: Pick<Transport, 'request'>, sessionId: string, endpoint: () => string, uuid: () => string,
    supportsVideo = true) {
    this.api = api
    this.sessionId = sessionId
    this.endpoint = endpoint
    this.uuid = uuid
    this.supportsVideo = supportsVideo
  }

  private async snapshot(path: string, signal: AbortSignal) {
    const headers = { 'X-Call-Endpoint': this.endpoint() }
    const result = await this.api.request<Schema['CallSnapshot']>(path, {
      headers, signal, sessionId: this.sessionId,
    })
    return result.enabled ? result.call : null
  }

  current(signal: AbortSignal) {
    return this.snapshot('/calls/current', signal)
  }

  byId(id: string, signal: AbortSignal) {
    return this.snapshot('/calls/' + encodeURIComponent(id), signal)
  }

  presented(id: string) {
    return this.api.request<void>('/calls/' + encodeURIComponent(id) + '/presented', {
      method: 'POST', sessionId: this.sessionId, headers: { 'X-Call-Endpoint': this.endpoint() },
    })
  }

  private async command(path: string, options: { chat?: Chat; answer?: boolean; video?: boolean }) {
    // A voice call can later carry video. Only explicit video invitations
    // change the request body, which legacy servers validate strictly.
    const { chat, answer } = options
    const video = this.supportsVideo && options.video
    const headers: Record<string, string> = {}
    if ((chat || answer) && this.supportsVideo) headers['X-Call-Video'] = '1'
    if (answer && video) headers['X-Call-Answer'] = 'video'
    const body = {
      request_id: this.uuid(), endpoint_id: this.endpoint(),
      ...(chat && { chat_id: chat.chat_id, membership_id: chat.membership_id }),
      ...(chat && video && { requested_media: 'video' }),
    }
    const send = () => this.api.request<Schema['CallSnapshot']>(path, {
      method: 'POST', sessionId: this.sessionId, body, headers, activity: true,
    })
    try {
      return (await send()).call
    } catch (reason) {
      // The response may be lost after the server assigned the endpoint.
      if (!(reason instanceof ApiError) || reason.code !== 'network_error') throw reason
      return (await send()).call
    }
  }

  dial(chat: Chat, video = false) {
    return this.command('/calls', { chat, video })
  }

  act(id: string, action: 'accept' | 'decline' | 'end', video = false) {
    return this.command('/calls/' + encodeURIComponent(id) + '/' + action, { answer: action === 'accept', video })
  }

  ticket(id: string, signal: AbortSignal) {
    return this.api.request<Ticket>('/calls/' + encodeURIComponent(id) + '/ticket', {
      method: 'POST', sessionId: this.sessionId, signal, body: { endpoint_id: this.endpoint() },
    })
  }

  async register({ token, device_secret }: VoipRegistration) {
    const send = (value: VoipRegistration['token']) => this.api.request<void>('/notifications/voip-device', {
      method: 'PUT', sessionId: this.sessionId, body: { device_secret, token: value },
    })
    try {
      await send(token)
      return token ? 'enabled' : 'foreground'
    } catch (reason) {
      // The server can accept the device key without APNs. Keep outgoing
      // and foreground calls functional when push delivery is unconfigured.
      if (!token || !(reason instanceof ApiError) ||
        reason.status !== 503 || reason.code !== 'push_unavailable') throw reason
      await send(null)
      return 'foreground'
    }
  }
}
