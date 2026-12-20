import type { SecurityEvent, SecurityPage } from '../../api/security'

// A newer page wins if a warning was updated while older events were loading.
// The journal is newest-first. The read-only thread runs in the opposite direction.
export function eventsFor(pages: SecurityPage[], important: boolean) {
  const events: SecurityEvent[] = []
  const seen = new Set<number>()
  for (const page of pages) {
    for (const event of page.items) {
      if (seen.has(event.id)) continue
      seen.add(event.id)
      if (!important || event.important) events.push(event)
    }
  }
  return important ? events.reverse() : events
}

// Keep the opening boundary stable across read receipts and incoming alerts.
// If it is on an older page, don't mislabel the first event we have loaded.
export function firstUnread(events: SecurityEvent[], opening: { unread: number; latest: number }) {
  let left = opening.unread
  if (!left) return -1
  for (let i = events.length - 1; i >= 0; i--) {
    if (events[i].id <= opening.latest && --left === 0) return i
  }
  return -1
}

// While a PUT is pending we don't queue later events. A fresh measurement after
// sync must still find them visible in the foreground before advancing the cursor.
export class SecurityReadCursor {
  private sending = false
  private confirmed = 0

  async observe(id: number, lastRead: number, save: (id: number) => Promise<void>) {
    if (this.sending || id <= Math.max(lastRead, this.confirmed)) return false
    this.sending = true
    try {
      await save(id)
      this.confirmed = id
      return true
    } finally {
      this.sending = false
    }
  }
}
