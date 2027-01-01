import type { Chat } from '../api/chat'
import type { VoiceTranscription } from '../api/media'
import { ApiError } from '../api/transport/http.ts'

type Scope = Pick<Chat, 'chat_id' | 'membership_id'>
type Request = (membership: string, message: string, signal: AbortSignal,
  body?: { retry_of?: string }) => Promise<VoiceTranscription>
type Panel = { state: 'checking' | 'queued' | 'running' | 'no_speech' | 'unavailable' | 'limited' | 'absent' }
  | { state: 'ready'; text: string }
  | { state: 'failed'; retry?: string }
  | { state: 'offline' }

// Owned by a single signed-in session. A hidden reader remembers only the
// user's decision to expand. It must GET a fresh result before showing text.
export class Transcriptions {
  private readers = new Map<string, Reader>()
  private readonly request: Request

  constructor(request: Request) { this.request = request }

  reader(chat: Scope, id: string) {
    const key = [chat.chat_id, chat.membership_id, id].join('/')
    const known = this.readers.get(key)
    if (known) return known
    const membership = chat.membership_id
    const reader = new Reader((signal, body) => this.request(membership, id, signal, body), keep => {
      if (keep) this.readers.set(key, reader)
      else if (this.readers.get(key) === reader) this.readers.delete(key)
    })
    return reader
  }

  forget(chat?: Scope, id?: string) {
    for (const [key, reader] of this.readers) {
      if (chat && !key.startsWith(chat.chat_id + '/' + chat.membership_id + '/')) continue
      if (!id || key.endsWith('/' + id)) reader.close()
    }
  }
}

export function pollDelay(ms?: number | null) {
  const suggested = typeof ms === 'number' && Number.isFinite(ms) ? ms : 3000
  return Math.min(10000, Math.max(2000, suggested + Math.random() * 400))
}

type Load = (signal: AbortSignal, body?: { retry_of?: string }) => Promise<VoiceTranscription>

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
    if (this.result && this.result.state !== 'absent' && !retry) return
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
      const row = await this.load(signal, body)
      if (signal.aborted) return
      switch (row.state) {
        case 'ready':
          if (typeof row.text !== 'string' || !row.text.trim()) throw new Error('Empty transcript')
          this.show({ state: 'ready', text: row.text })
          break
        case 'running':
        case 'queued':
          this.show({ state: row.state })
          this.timer = setTimeout(this.check, pollDelay(row.poll_after_ms))
          break
        case 'no_speech':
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
      } else if ([401, 403, 404, 409, 422].includes(status)) {
        this.retain(false)
        this.show({ state: 'unavailable' })
      } else if (body) {
        // A lost POST response is ambiguous. Recover with GET, never auto-create.
        this.timer = setTimeout(this.check, 2000)
      } else {
        this.show({ state: 'offline' })
      }
    } finally {
      if (!signal.aborted) this.request = undefined
    }
  }
}
