import type { Chat } from '../api/chat'
import type { TypingSignal, TypingWriter } from '../api/transport/events'

type Target = Pick<Chat, 'chat_id' | 'membership_id'>
const renewAfter = 2000
const idle = 3000
const lifetime = 6000

/** Only the visible conversation of the live session can own a typing series. */
export class TypingTracker {
  private target?: Target
  private write?: TypingWriter
  private lastSent?: number
  private pause?: ReturnType<typeof setTimeout>
  private expiry?: ReturnType<typeof setTimeout>
  private sources = new Map<string, number>()
  private listeners = new Set<() => void>()
  private now: () => number

  constructor(now = () => performance.now()) { this.now = now }

  subscribe = (notify: () => void) => {
    this.listeners.add(notify)
    return () => { this.listeners.delete(notify) }
  }

  private matches(chat?: Target) {
    return !!chat && chat.chat_id === this.target?.chat_id && chat.membership_id === this.target.membership_id
  }

  visible(chat?: Target) { return this.matches(chat) && this.sources.size > 0 }

  select(chat?: Target) {
    if (this.matches(chat)) return
    this.reset()
    this.target = chat
  }

  connected(write?: TypingWriter) {
    this.write = undefined
    this.reset()
    this.write = write
  }

  reset() {
    this.stop()
    clearTimeout(this.expiry)
    if (!this.sources.size) return
    this.sources.clear()
    this.notify()
  }

  input(chat: Target, nonempty: boolean) {
    if (!this.write || !this.matches(chat)) return
    if (!nonempty) return this.stop()
    const time = this.now()
    if (this.lastSent === undefined || time - this.lastSent >= renewAfter) {
      this.write(chat.chat_id, chat.membership_id, true)
      this.lastSent = time
    }
    clearTimeout(this.pause)
    this.pause = setTimeout(() => this.stop(), idle)
  }

  stop(chat?: Target) {
    if (chat && !this.matches(chat)) return
    clearTimeout(this.pause)
    if (this.lastSent !== undefined && this.target) {
      this.write?.(this.target.chat_id, this.target.membership_id, false)
    }
    this.lastSent = undefined
  }

  receive(signal: TypingSignal) {
    if (!this.write || signal.chatId !== this.target?.chat_id) return
    const before = this.sources.size > 0
    if (signal.active) this.sources.set(signal.source, this.now() + lifetime)
    else this.sources.delete(signal.source)
    this.schedule(before)
  }

  private notify() { for (const listener of this.listeners) listener() }

  private schedule(before: boolean) {
    clearTimeout(this.expiry)
    const time = this.now()
    let next = Infinity
    for (const [source, deadline] of this.sources) {
      if (deadline <= time) this.sources.delete(source)
      else next = Math.min(next, deadline)
    }
    if (this.sources.size) this.expiry = setTimeout(() => this.schedule(true), Math.ceil(next - time))
    if (before !== (this.sources.size > 0)) this.notify()
  }
}
