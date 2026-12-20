import assert from 'node:assert/strict'
import test from 'node:test'
import type { Chat, PresenceSnapshot } from '../src/api/chat'
import { lastSeenLabel } from '../src/features/presence/labels.ts'
import { localPresence, PresenceTracker } from '../src/sync/presence.ts'

const direct = {
  chat_id: 'a', peer: { account_id: 'other' }, kind: 'direct', last_message: { created_seq: '1' },
  blocked: false, blocked_by_me: false,
} as Chat
const snapshot = {
  server_time: '2026-12-20T12:00:00Z',
  items: [{ chat_id: 'a', online: true, last_seen_at: null }],
}
const flush = () => new Promise(resolve => setImmediate(resolve))

test('last seen uses Russian past-tense forms at second, minute, hour and day boundaries', () => {
  for (const [seconds, text] of [
    [0, 'только что'], [1, '1 секунду назад'], [2, '2 секунды назад'], [11, '11 секунд назад'],
    [14, '14 секунд назад'], [21, '21 секунду назад'], [59, '59 секунд назад'],
    [60, '1 минуту назад'], [119, '1 минуту назад'], [120, '2 минуты назад'],
    [780, '13 минут назад'], [3540, '59 минут назад'], [3600, '1 час назад'],
    [4 * 3600, '4 часа назад'], [12 * 3600, '12 часов назад'], [23 * 3600, '23 часа назад'],
    [86400, '1 сутки назад'], [2 * 86400, '2 суток назад'], [11 * 86400, '11 суток назад'],
    [21 * 86400, '21 сутки назад'], [111 * 86400, '111 суток назад'],
  ] as const) assert.equal(lastSeenLabel(seconds * 1000).full, 'Был в сети ' + text)
  assert.equal(lastSeenLabel(-200).full, 'Был в сети только что')
  assert.equal(lastSeenLabel(59999.8).next, 1)
  assert.equal(lastSeenLabel(60_000).next, 60_000)
  assert.equal(lastSeenLabel(3_599_995).next, 5)
  assert.equal(lastSeenLabel(3_600_000).next, 3_600_000)
  assert.equal(lastSeenLabel(86_400_035).next, 86_399_965)
  assert.equal(lastSeenLabel(75_000).compact, 'Был в сети 1 мин назад')
})

test('presence uses server elapsed time, handles clock skew and rejects inconsistent timestamps', () => {
  const values = localPresence({ ...snapshot, items: [
    ...snapshot.items,
    { chat_id: 'b', online: false, last_seen_at: '2026-12-20T14:58:28.850+03:00' },
    { chat_id: 'c', online: false, last_seen_at: '2026-12-20T12:00:05Z' },
    { chat_id: 'd', online: false, last_seen_at: 'invalid' },
    { chat_id: 'e', online: false, last_seen_at: null },
    { chat_id: 'f', online: true, last_seen_at: '2026-12-20T11:00:00Z' },
  ] }, 500)
  assert.deepEqual([...values], [['a', 'online'], ['b', -90650], ['c', 500]])
  assert.equal(localPresence({ ...snapshot, server_time: 'invalid' }, 100).size, 0)
})

test('background, blocks, empty direct chats and groups never show a cached status', async () => {
  let count = 0
  const tracker = new PresenceTracker(async () => { count++; return snapshot })
  const blocked = { ...direct, blocked: true }
  const byMe = { ...direct, blocked_by_me: true }
  const empty = { ...direct, last_message: null }
  const group: Chat = { ...direct, kind: 'group', peer: null }
  tracker.connected(true)
  tracker.reconcile([blocked, byMe, empty, group])
  assert.equal(count, 0)
  tracker.reconcile([direct])
  await flush()
  assert.equal(tracker.get(direct), 'online')
  for (const hidden of [blocked, byMe, empty, group]) assert.equal(tracker.get(hidden), undefined)
  tracker.reconcile([direct])
  assert.equal(count, 1)
  tracker.connected(false)
  assert.equal(tracker.get(direct), undefined)
  tracker.refresh()
  assert.equal(count, 1)
  tracker.connected(true)
  await flush()
  assert.equal(tracker.get(direct), 'online')
  tracker.reconcile([blocked])
  assert.equal(tracker.get(direct), undefined)
})

test('overlapping hints coalesce and late responses cannot undo a block or disconnect', async () => {
  const requests: { request: PromiseWithResolvers<PresenceSnapshot>; signal: AbortSignal }[] = []
  const tracker = new PresenceTracker(signal => {
    const request = Promise.withResolvers<PresenceSnapshot>()
    requests.push({ signal, request })
    return request.promise
  })
  tracker.reconcile([direct])
  tracker.connected(true)
  for (let i = 0; i < 10; i++) tracker.refresh()
  assert.equal(requests.length, 1)
  requests[0].request.resolve(snapshot)
  await flush()
  assert.equal(requests.length, 2)
  assert.equal(tracker.get(direct), 'online')
  tracker.reconcile([{ ...direct, blocked: true }])
  assert.ok(requests[1].signal.aborted)
  requests[1].request.resolve(snapshot)
  await flush()
  assert.equal(tracker.get(direct), undefined)
  tracker.reconcile([direct])
  tracker.connected(false)
  assert.ok(requests[2].signal.aborted)
  requests[2].request.resolve(snapshot)
  await flush()
  assert.equal(tracker.get(direct), undefined)
  tracker.connected(true)
  requests[3].request.resolve(snapshot)
  await flush()
  assert.equal(tracker.get(direct), 'online')
  tracker.refresh()
  requests[4].request.reject(new Error('offline'))
  await flush()
  assert.equal(tracker.get(direct), undefined)
})
