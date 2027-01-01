import type { Chat, ChatList } from '../api/chat'
import type { VoiceTranscription } from '../api/media'
import { ApiError } from '../api/transport/http.ts'

type Scope = Pick<Chat, 'chat_id' | 'membership_id'>
type Request = (membership: string, message: string, signal: AbortSignal,
  body?: { retry_of?: string }) => Promise<VoiceTranscription>
type Progress = 'local' | 'server'
type Panel = { state: 'checking' | 'queued' | 'running' | 'no_speech' | 'unavailable' | 'limited' | 'absent'
    | Progress | 'local_failed' }
  | { state: 'ready'; text: string; local?: true }
  | { state: 'failed'; retry?: string }
  | { state: 'offline' }

export type TranscriptionMode = 'device' | 'hybrid' | 'server'
export function transcriptionMode(flags: ChatList['capabilities']): TranscriptionMode | undefined {
  if (flags?.local_voice_transcription === true) return flags.voice_transcription === true ? 'hybrid' : 'device'
  if (flags?.voice_transcription === true) return 'server'
}

type Device = {
  mode(): TranscriptionMode | undefined
  supports(duration: number): boolean
  audio(membership: string, message: string, signal: AbortSignal): Promise<ArrayBuffer>
  recognize(audio: ArrayBuffer, duration: number, signal: AbortSignal): Promise<string>
}
type LocalResult = { state: 'ready' | 'no_speech'; local: true; text: string }
type Result = (VoiceTranscription & { local?: true }) | { state: 'local_failed' }
type Load = (signal: AbortSignal, body: { retry_of?: string } | undefined,
  report: (state: Progress) => void) => Promise<Result>

const denied = (error: unknown) => error instanceof ApiError && [401, 403, 404, 409, 422].includes(error.status)

// Owned by a single signed-in session. A hidden reader remembers only the
// user's decision to expand. It must GET a fresh result before showing text.
export class Transcriptions {
  private readers = new Map<string, Reader>()
  private cache = new Map<string, LocalResult>()
  private tail = Promise.resolve()
  private readonly request: Request
  private readonly device?: Device

  constructor(request: Request, device?: Device) {
    this.request = request
    this.device = device
  }

  reader(chat: Scope, id: string, duration = 0) {
    const key = [chat.chat_id, chat.membership_id, id].join('/')
    const known = this.readers.get(key)
    if (known) return known
    const membership = chat.membership_id
    const reader = new Reader((signal, body, report) =>
      this.load(key, membership, id, duration, signal, body, report), keep => {
      if (keep) this.readers.set(key, reader)
      else if (this.readers.get(key) === reader) this.readers.delete(key)
    })
    return reader
  }

  private recognize(device: Device, membership: string, id: string, duration: number, signal: AbortSignal) {
    // Serialize recognition, queuing identifiers instead of audio buffers.
    const job = this.tail.then(async () => {
      if (signal.aborted || !device.supports(duration)) return
      const audio = await device.audio(membership, id, signal)
      if (signal.aborted) return
      try {
        return (await device.recognize(audio, duration, signal)).trim()
      } catch {
        // A decoder or engine failure permits fallback. Access and attachment errors propagate.
        return undefined
      }
    })
    this.tail = job.then(() => {}, () => {})
    return job
  }

  private async load(key: string, membership: string, id: string, duration: number,
    signal: AbortSignal, body: { retry_of?: string } | undefined, report: (state: Progress) => void): Promise<Result> {
    const device = this.device
    const mode = device?.mode()
    const request = (post?: typeof body) => {
      if (post) report('server')
      return this.request(membership, id, signal, post)
    }
    if (!device || mode === 'server' || (mode === 'hybrid' && body?.retry_of)) return request(body)
    if (!mode) throw new ApiError(409, 'transcription_disabled')
    const check = async (): Promise<VoiceTranscription> => {
      const row = await request()
      // During a staged rollout the server API can be live before Inbox
      // publishes it. In device-only mode a GET grants access, nothing else.
      return mode === 'device' ? { state: 'absent' } : row
    }
    try {
      // Reuse a shared result or in-flight server job before downloading audio.
      const status = await check()
      if (signal.aborted || (status.state !== 'absent' && status.state !== 'failed')) return status
      const known = this.cache.get(key)
      if (known) return known
      if (!body) return status // passive refresh, including a return from background

      if (device.supports(duration)) {
        report('local')
        const text = await this.recognize(device, membership, id, duration, signal)
        if (signal.aborted) return status
        if (text !== undefined) {
          // Access, membership or a shared result may have changed during inference.
          const latest = await check()
          if (signal.aborted || (latest.state !== 'absent' && latest.state !== 'failed')) return latest
          const result: LocalResult = { state: text ? 'ready' : 'no_speech', text, local: true }
          if (this.cache.size >= 12) this.cache.delete(this.cache.keys().next().value!)
          this.cache.set(key, result)
          return result
        }
      }
      if (mode === 'device') return { state: 'local_failed' }
      if (status.state === 'failed' || signal.aborted) return status
      return await request({})
    } catch (error) {
      if (denied(error)) this.cache.delete(key)
      throw error
    }
  }

  forget(chat?: Scope, id?: string) {
    for (const key of new Set([...this.readers.keys(), ...this.cache.keys()])) {
      if (chat && !key.startsWith(chat.chat_id + '/' + chat.membership_id + '/')) continue
      if (id && !key.endsWith('/' + id)) continue
      this.readers.get(key)?.close()
      this.cache.delete(key)
    }
  }
}

export function pollDelay(ms?: number | null) {
  const suggested = typeof ms === 'number' && Number.isFinite(ms) ? ms : 3000
  return Math.min(10000, Math.max(2000, suggested + Math.random() * 400))
}

class Reader {
  private readonly load: Load
  private readonly retain: (keep: boolean) => void
  private watchers = new Set<() => void>()
  private result?: Panel
  private visible?: () => boolean
  private request?: AbortController
  private timer?: ReturnType<typeof setTimeout>
  private retryAt = 0

  constructor(load: Load, retain: (keep: boolean) => void) {
    this.load = load
    this.retain = retain
  }

  get = () => this.result
  subscribe = (notify: () => void) => {
    this.watchers.add(notify)
    return () => { this.watchers.delete(notify) }
  }

  private show(result?: Panel) {
    this.result = result
    this.watchers.forEach(notify => notify())
  }

  private stop() {
    this.request?.abort()
    this.request = undefined
    clearTimeout(this.timer)
  }

  close = () => {
    this.stop()
    this.retain(false)
    this.show()
  }

  // At most one feed (the continuous feed or a reply context) is active.
  attach(visible: () => boolean) {
    this.visible = visible
    // Let route selection bind the current membership before resuming.
    if (this.result) this.timer = setTimeout(this.check, 0)
    return () => {
      if (this.visible !== visible) return
      this.visible = undefined
      this.stop()
      if (this.result?.state === 'unavailable') this.close()
      else if (this.result) this.show({ state: 'checking' })
    }
  }

  open = () => {
    if (!this.visible || this.request) return
    this.retain(true)
    if (this.retryAt > Date.now()) return this.check()
    if (this.result?.state === 'offline') return this.check()
    const retry = this.result?.state === 'failed' ? this.result.retry : undefined
    if (this.result && this.result.state !== 'absent' && this.result.state !== 'local_failed' && !retry) return
    this.show({ state: 'checking' })
    void this.fetch(retry ? { retry_of: retry } : {})
  }

  private check = () => {
    clearTimeout(this.timer)
    if (!this.visible || this.request) return
    const delay = this.retryAt - Date.now()
    if (delay > 0) {
      this.show({ state: 'limited' })
      this.timer = setTimeout(this.check, Math.min(delay, 60000))
    } else if (!this.visible()) {
      // FlatList retains offscreen rows. Do not fetch them while scrolling.
      this.timer = setTimeout(this.check, 2000)
    } else {
      if (this.result?.state === 'offline') this.show({ state: 'checking' })
      void this.fetch()
    }
  }

  private async fetch(body?: { retry_of?: string }) {
    const { signal } = this.request = new AbortController()
    try {
      const row = await this.load(signal, body, state => { if (!signal.aborted) this.show({ state }) })
      if (signal.aborted) return
      switch (row.state) {
        case 'ready':
          if (typeof row.text !== 'string' || !row.text.trim()) throw new Error('Empty transcript')
          this.show({ state: 'ready', text: row.text, ...(row.local && { local: true }) })
          break
        case 'running':
        case 'queued':
          this.show({ state: row.state })
          this.timer = setTimeout(this.check, pollDelay(row.poll_after_ms))
          break
        case 'no_speech':
        case 'local_failed':
        case 'absent':
          this.show({ state: row.state })
          break
        case 'failed':
          this.show({ state: 'failed', retry: row.retryable && row.retry_of || undefined })
          break
        default:
          throw new Error('Unknown transcription status')
      }
    } catch (error) {
      if (signal.aborted) return
      const status = error instanceof ApiError ? error.status : 0
      if (status === 429) {
        this.retryAt = Date.now() + (error instanceof ApiError && error.retryAfterMs || 10000)
        this.show({ state: 'limited' })
        this.timer = setTimeout(this.check, Math.min(this.retryAt - Date.now(), 60000))
      } else if (denied(error)) {
        this.retain(false)
        this.show({ state: 'unavailable' })
      } else if (this.result?.state === 'server') {
        // A lost POST response is ambiguous. Recover with GET, never auto-create.
        this.timer = setTimeout(this.check, 2000)
      } else if (body) {
        this.show({ state: 'local_failed' })
      } else {
        this.show({ state: 'offline' })
      }
    } finally {
      if (!signal.aborted) this.request = undefined
    }
  }
}
