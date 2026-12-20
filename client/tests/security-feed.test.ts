import assert from 'node:assert/strict'
import test from 'node:test'
import type { SecurityEvent, SecurityPage } from '../src/api/security'
import { eventsFor, firstUnread, SecurityReadCursor } from '../src/features/security/events.ts'
import { titleFor } from '../src/features/security/strings.ts'

function event(id: number, kind: SecurityEvent['kind'], important: boolean, count = 1): SecurityEvent {
  return {
    id, kind, important, count, created_at: '2026-12-19T10:00:00Z', session_id: null,
    device_name: 'iPhone', os: null, version: null, ip: null, region: null,
  }
}

function page(...items: SecurityEvent[]): SecurityPage {
  return { items, next_before: null, unread_count: 0, last_read_id: 0 }
}

test('the journal and system chat use different orders, without copying private journal rows into alerts', () => {
  const pages = [page(event(8, 'logout', false), event(7, 'session_revoked', true)),
    page(event(5, 'login', true), event(3, 'registration', false))]
  assert.deepEqual(eventsFor(pages, false).map(e => e.id), [8, 7, 5, 3])
  assert.deepEqual(eventsFor(pages, true).map(e => e.id), [5, 7])
  assert.deepEqual(eventsFor([page(event(1, 'login_failed', false))], true), [])
  assert.deepEqual(eventsFor([], true), [])
})

test('coalesced alerts retain the newest count across page boundaries', () => {
  const pages = [page(event(10, 'login_failed', true, 6)),
    page(event(10, 'login_failed', true, 5), event(6, 'login', true))]
  const events = eventsFor(pages, true)
  assert.deepEqual(events.map(e => e.id), [6, 10])
  assert.match(titleFor(events[1]), /6$/)
  assert.deepEqual(pages[1].items.map(e => e.count), [5, 1])
})

test('new activities do not move the opening divider when a previous page comes in', () => {
  const opening = { unread: 2, latest: 6 }
  const events = [1, 3, 6, 8].map(id => event(id, 'login', true))
  assert.equal(firstUnread(events.slice(2), opening), -1)
  assert.equal(firstUnread(events, opening), 1)
  assert.equal(firstUnread(events, { ...opening, unread: 0 }), -1)
})

test('a late GET cannot repeat a read, and a newer row is re-measured after the previous PUT', async () => {
  const cursor = new SecurityReadCursor()
  const sent: number[] = []
  const saved = Promise.withResolvers<void>()
  async function send(id: number) {
    sent.push(id)
    await saved.promise
  }
  const first = cursor.observe(3, 0, send)
  assert.equal(await cursor.observe(5, 0, send), false)
  saved.resolve()
  assert.equal(await first, true)
  assert.deepEqual(sent, [3])
  assert.equal(await cursor.observe(3, 0, send), false)
  assert.equal(await cursor.observe(5, 3, send), true)
  assert.equal(await cursor.observe(6, 7, send), false)
  assert.deepEqual(sent, [3, 5])
})

test('an unacknowledged PUT can retry after reconnect unless already read on another device', async () => {
  const cursor = new SecurityReadCursor()
  const failed = async () => { throw new Error('offline') }
  await assert.rejects(cursor.observe(8, 3, failed), /offline/)
  assert.equal(await cursor.observe(8, 3, async () => {}), true)
  await assert.rejects(cursor.observe(9, 8, failed), /offline/)
  assert.equal(await cursor.observe(9, 10, failed), false)
})
