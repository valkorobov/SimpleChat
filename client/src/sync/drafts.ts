import type { Chat, History } from '../api/chat'
import type { Anchor } from '../features/thread/geometry'
import { firstUnread } from '../features/thread/timeline.ts'
import type { SavedDraft } from '../storage/draftsStore'

export const SAVE_DELAY = 250

// Once handed to the storage queue, writes are serialized. Replace the timer
// on every edit so an old callback cannot restore a draft after it was sent.
export function draftBuffer(write: (chat: Chat, value?: SavedDraft) => Promise<boolean>,
  notify: (chat: Chat, ok: boolean) => void) {
  type Change = { chat: Chat; value?: SavedDraft; timer?: ReturnType<typeof setTimeout>; saving?: Promise<boolean> }
  const dirty = new Map<string, Change>()
  const persisted = new Set<string>()

  function cancel(id: string) {
    clearTimeout(dirty.get(id)?.timer)
    dirty.delete(id)
  }

  function flush(id: string) {
    const change = dirty.get(id)
    if (!change || change.saving) return change?.saving
    clearTimeout(change.timer)
    change.saving = write(change.chat, change.value).then(ok => {
      // An earlier write can already be in SQLite when the user presses Send.
      // Remember its outcome even if a newer edit superseded the timer.
      if (ok) {
        if (change.value?.text || change.value?.replyId) persisted.add(id)
        else persisted.delete(id)
      }
      if (dirty.get(id) !== change) return ok
      change.saving = undefined
      const done = ok || (!change.value?.text && !change.value?.replyId && !persisted.has(id))
      if (done) dirty.delete(id)
      notify(change.chat, done)
      return done
    })
    return change.saving
  }

  function update(chat: Chat, value?: SavedDraft, immediately = false) {
    const id = chat.membership_id
    cancel(id)
    const change: Change = { chat, value }
    dirty.set(id, change)
    if (immediately) return flush(id)
    change.timer = setTimeout(() => { if (dirty.get(id) === change) void flush(id) }, SAVE_DELAY)
  }

  return {
    update, flush,
    restored(id: string) { persisted.add(id) },
    forget(id: string) { cancel(id); persisted.delete(id) },
    flushAll() { for (const id of dirty.keys()) void flush(id) },
    async consume(chat: Chat, remaining?: SavedDraft) {
      // Never send a version that can reappear on restart. With no previously
      // saved version, unavailable storage must not block network-only use.
      const ok = await update(chat, remaining, true)
      return !!ok || !persisted.has(chat.membership_id)
    },
  }
}

export function restorePosition(positions: Map<string, Anchor>, chat: Chat, history: History,
  accountId: string, anchor?: Anchor) {
  if (!anchor || positions.has(chat.membership_id) || chat.membership_id !== history.membership_id) return
  const { items } = history
  if (items.some(row => row.message_id === anchor.id)) {
    positions.set(chat.membership_id, anchor)
    return
  }
  // An old position is not a request to paginate. The local unread boundary
  // is usable only if the page includes the full opening snapshot.
  if (BigInt(history.snapshot_seq) < BigInt(chat.last_event_seq)) return
  const unread = firstUnread(items, {
    count: chat.unread_count, last: chat.last_event_seq, read: chat.last_read_seq,
  }, accountId)
  if (unread >= 0) positions.set(chat.membership_id, { id: items[unread].message_id, offset: 0 })
}
