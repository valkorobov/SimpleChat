import assert from 'node:assert/strict'
import { setImmediate } from 'node:timers/promises'
import { test, type TestContext } from 'node:test'
import type { Chat, ChatList, History } from '../src/api/chat'
import { ApiError, type Session } from '../src/api/transport/http.ts'
import { CACHE_TTL, type ChatCache, type ListSnapshot, type SavedHistory } from '../src/storage/types.ts'
import { AccessTime, caughtUp, createAccess, readableHistory } from '../src/sync/offline.ts'

const instant = Date.UTC(2026, 11, 27, 8)
const owner = { origin: 'https://test.invalid', sessionId: 'session', accountId: 'owner' }
const session: Session = { session_id: owner.sessionId,
  profile: { account_id: owner.accountId, display_name: 'Я', username: 'test' } }
const chat = { chat_id: 'a', membership_id: 'first', last_event_seq: '9007199254740993', hidden: false } as Chat
const list = { items: [chat] }
const history: History = { membership_id: chat.membership_id, items: [], has_more: false, snapshot_seq: chat.last_event_seq }
const page = { history, checkedAt: instant }

async function setup(t: TestContext, cached: ListSnapshot | 'expired' | Promise<ListSnapshot> = { list, checkedAt: instant },
  savedOwner = async () => owner) {
  const clock = { wall: () => now, elapsed: () => elapsed }
  let now = instant
  let elapsed = 0
  let current: Session | null = null
  let publish: (session: Session | null) => void = () => {}
  const auth = Promise.withResolvers<Session | null>()
  const fresh = Promise.withResolvers<ChatList>()
  const stored: number[] = []
  const anchors = new Map<string, { id: string; offset: number }>()
  const checkpoints: Array<{ time: number; locked?: boolean }> = []
  const cache: ChatCache = {
    restore: async () => cached,
    read: async () => page,
    saveList: async (_, __, stamp) => { stored.push(stamp) },
    checkpoint: async (_, time, locked) => { checkpoints.push({ time, locked }) },
    bind: async () => {}, saveHistory: async () => {}, dropHistory: async () => {},
  }
  let lists = 0
  const access = createAccess({
    api: {
      current: () => current,
      restore: async () => {
        current = await auth.promise
        return current
      },
      subscribe(listener) { publish = listener; return () => {} },
      async forgetUnrestoredSession() { current = null },
    },
    clock, cache, origin: () => owner.origin, savedOwner,
    position: async (_, chat) => anchors.get(chat.membership_id),
    getList: () => { lists++; return fresh.promise },
  })
  t.after(access.mount())
  await setImmediate()
  return { access, cache, auth, fresh, stored, anchors, checkpoints, get lists() { return lists },
    advance(wall: number, mono = wall) { now += wall; elapsed += mono },
    revoke() { current = null; publish(null) },
  }
}

test('a cold read restores the saved offset only for the current unexpired selection', async t => {
  const { access, anchors, cache } = await setup(t)
  const anchor = { id: 'm', offset: -30 }
  anchors.set(chat.membership_id, anchor)
  const saved = { ...page, history: { ...history, items: [{ message_id: anchor.id }] } } as SavedHistory
  const delayed = Promise.withResolvers<SavedHistory>()
  cache.read = () => delayed.promise
  const old = access.select(chat)
  await access.select()
  delayed.resolve(saved)
  await old
  assert.equal(access.positions.size, 0)
  cache.read = async () => ({ ...saved, checkedAt: instant - CACHE_TTL })
  await access.select(chat)
  assert.equal(access.positions.size, 0)
  cache.read = async () => saved
  await access.select(chat)
  assert.deepEqual(access.positions.get(chat.membership_id), anchor)
})

test('the local reader works while both network steps are pending, without treating refresh as a new grant', async t => {
  const { access, auth, fresh, stored, advance } = await setup(t)
  assert.equal(access.snapshot().kind, 'local')
  await access.select(chat)
  const before = access.snapshot()
  assert.ok(before.kind === 'local' && before.saved?.history === history)
  access.positions.set(chat.membership_id, { id: 'm', offset: 19 })
  advance(1000)
  auth.resolve(session)
  await setImmediate()
  assert.equal(access.snapshot().kind, 'local')
  assert.deepEqual(stored, [])
  advance(2000)
  fresh.resolve(list)
  await setImmediate()
  const after = access.snapshot()
  assert.ok(after.kind === 'live')
  assert.equal(after.boot.selected, chat)
  assert.equal(after.boot.positions.get('first')?.offset, 19)
  assert.deepEqual(stored, [instant + 1000])
})

test('dismissed, hidden or replaced participation cannot receive the old route or anchor', async t => {
  const { access, auth, fresh } = await setup(t)
  await access.select(chat)
  access.positions.set('first', { id: 'm', offset: 5 })
  auth.resolve(session)
  fresh.resolve({ items: [{ ...chat, membership_id: 'next' }] })
  await setImmediate()
  const after = access.snapshot()
  assert.ok(after.kind === 'live')
  assert.equal(after.boot.selected, undefined)
  assert.equal(after.boot.droppedChatId, chat.chat_id)
  assert.equal(after.boot.positions.size, 0)
})

test('a route left behind an expired list cannot reopen a new membership with the same id', async t => {
  const { access, advance, auth, fresh } = await setup(t)
  await access.select(chat)
  advance(CACHE_TTL)
  access.check()
  assert.equal(access.snapshot().kind, 'expired')
  auth.resolve(session)
  fresh.resolve({ items: [{ ...chat, membership_id: 'next' }] })
  await setImmediate()
  const after = access.snapshot()
  assert.ok(after.kind === 'live')
  assert.equal(after.boot.selected, undefined)
  assert.equal(after.boot.droppedChatId, chat.chat_id)
})

test('24 hours is an exclusive boundary even during a list timeout after refresh', async t => {
  const { access, auth, advance, fresh, checkpoints, stored } = await setup(t)
  auth.resolve(session)
  await setImmediate()
  fresh.reject(new ApiError(503, 'unavailable'))
  await setImmediate()
  advance(CACHE_TTL - 1)
  access.check()
  assert.equal(access.snapshot().kind, 'local')
  advance(1)
  access.check()
  assert.equal(access.snapshot().kind, 'expired')
  assert.equal(checkpoints.at(-1)?.locked, true)
  assert.deepEqual(stored, [])
  advance(-1000, 0)
  access.check()
  assert.equal(access.snapshot().kind, 'expired')
})

test('sleep advances the deadline, and a wall-clock rollback locks the cached account', async t => {
  for (const [wall, mono] of [[1000, CACHE_TTL], [-1, 2000]]) {
    const { access, advance } = await setup(t)
    await access.select(chat)
    access.resume(false)
    advance(wall, mono)
    access.resume(true)
    assert.equal(access.snapshot().kind, 'expired')
  }
  const time = new AccessTime({ wall: () => NaN, elapsed: () => 1 })
  assert.equal(time.now(), Infinity)
})

test('an unchecked history has its own deadline, independent of list renewal', async t => {
  const { access, cache, advance } = await setup(t)
  cache.read = async () => ({ ...page, checkedAt: instant - CACHE_TTL + 1 })
  await access.select(chat)
  const initial = access.snapshot()
  assert.ok(initial.kind === 'local' && initial.saved)
  advance(1)
  access.check(true)
  const stale = access.snapshot()
  assert.ok(stale.kind === 'local' && !stale.saved)
  await access.select(chat)
  const repeated = access.snapshot()
  assert.ok(repeated.kind === 'local' && !repeated.saved)
})

test('active history expiry leaves only the most recent membership list and closes the old stack', async t => {
  const { access, advance, auth, fresh } = await setup(t)
  auth.resolve(session)
  fresh.resolve(list)
  await setImmediate()
  const active = access.snapshot()
  assert.ok(active.kind === 'live')
  active.boot.watchHistory(instant, chat.chat_id)
  advance(5000)
  active.boot.confirmList({ items: [] }, instant + 5000)
  advance(CACHE_TTL - 5000)
  access.check()
  const local = access.snapshot()
  assert.ok(local.kind === 'local')
  assert.equal(local.droppedChatId, chat.chat_id)
  assert.deepEqual(local.snapshot.list.items, [])
})

test('revocation beats a delayed disk read and a concurrent network result', async t => {
  const { access, auth, fresh, revoke, cache, stored } = await setup(t)
  const pending = Promise.withResolvers<SavedHistory>()
  cache.read = () => pending.promise
  const selecting = access.select(chat)
  auth.resolve(session)
  await setImmediate()
  revoke()
  pending.resolve(page)
  fresh.resolve(list)
  await selecting
  await setImmediate()
  assert.equal(access.snapshot().kind, 'login')
  assert.deepEqual(stored, [])
})

test('a late disk result never replaces live data, and retries share the request', async t => {
  const disk = Promise.withResolvers<ListSnapshot>()
  const setupResult = await setup(t, disk.promise)
  const { access, auth, fresh } = setupResult
  auth.resolve(session)
  await setImmediate()
  await Promise.all([access.retry(), access.retry()])
  assert.equal(setupResult.lists, 1)
  fresh.resolve({ items: [] })
  await setImmediate()
  disk.resolve({ list, checkedAt: instant })
  await setImmediate()
  const state = access.snapshot()
  assert.ok(state.kind === 'live')
  assert.deepEqual(state.boot.initial.items, [])
})

test('retries do not bypass an expired or forgotten session', async t => {
  const { access, auth } = await setup(t, 'expired')
  assert.equal(access.snapshot().kind, 'expired')
  await access.forget()
  auth.resolve(session)
  await setImmediate()
  assert.equal(access.snapshot().kind, 'login')
})

test('matching membership and cursor are necessary, and a newer WSS hint forces reconciliation', () => {
  assert.ok(caughtUp(history, chat))
  assert.equal(caughtUp(undefined, chat), false)
  assert.equal(caughtUp({ ...history, membership_id: 'old' }, chat), false)
  assert.equal(caughtUp({ ...history, snapshot_seq: '9007199254740992' }, chat), false)
  assert.equal(caughtUp(history, chat, '9007199254740994'), false)
})

test('a pending delta permits read-only preview only within both deadlines and the same visible timeline', () => {
  const ahead = { ...chat, last_event_seq: '9007199254740994' }
  const old = { ...page, checkedAt: instant - 1 }
  assert.equal(readableHistory(old, ahead, instant, instant + CACHE_TTL - 2), old)
  assert.equal(readableHistory(old, ahead, instant, instant + CACHE_TTL - 1), undefined)
  assert.equal(readableHistory(page, ahead, instant - 1, instant + CACHE_TTL - 1), undefined)
  assert.equal(readableHistory(page, { ...ahead, hidden: true }, instant, instant), undefined)
  assert.equal(readableHistory(page, { ...ahead, membership_id: 'changed' }, instant, instant), undefined)
  assert.equal(readableHistory(page, { ...ahead, last_event_seq: '9007199254740992' }, instant, instant), undefined)
  assert.equal(readableHistory(page, chat, instant, instant - 1), undefined)
})

test('unlock retries the local binding without waiting for the network', async t => {
  let locked = true
  const { access } = await setup(t, undefined, async () => {
    if (locked) throw new ApiError(0, 'secure_storage_failed')
    return owner
  })
  assert.deepEqual(access.snapshot(), { kind: 'error', error: 'secureStorage' })
  access.resume(false)
  locked = false
  access.resume(true)
  await setImmediate()
  assert.equal(access.snapshot().kind, 'local')
})

test('sleep that exhausts only the history deadline persists a checkpoint even if the wall clock stalls', async t => {
  const { access, cache, advance, checkpoints } = await setup(t)
  cache.read = async () => ({ ...page, checkedAt: instant - CACHE_TTL + 1000 })
  await access.select(chat)
  access.resume(false)
  advance(0, 1000)
  access.resume(true)
  const state = access.snapshot()
  assert.ok(state.kind === 'local' && !state.saved)
  assert.equal(checkpoints.at(-1)?.time, instant + 1000)
})

test('a list response suspended for a full day cannot revive expired data on wake', async t => {
  const { access, advance, auth, fresh, stored } = await setup(t)
  auth.resolve(session)
  await setImmediate()
  access.resume(false)
  advance(0, CACHE_TTL)
  fresh.resolve(list)
  await setImmediate()
  assert.equal(access.snapshot().kind, 'expired')
  assert.deepEqual(stored, [])
})

test('navigation only reads visible snapshot memberships and clears the target on Back', async t => {
  const hidden = { ...chat, chat_id: 'b', membership_id: 'second', hidden: true }
  const { access, cache, auth, fresh } = await setup(t, { list: { items: [chat, hidden] }, checkedAt: instant })
  let reads = 0
  cache.read = async () => { reads++; return page }
  await access.select({ ...hidden, hidden: false })
  await access.select({ ...chat, membership_id: 'replaced' })
  assert.equal(reads, 0)
  await access.select(chat)
  await access.select()
  assert.equal(reads, 1)
  auth.resolve(session)
  fresh.resolve(list)
  await setImmediate()
  const state = access.snapshot()
  assert.ok(state.kind === 'live')
  assert.equal(state.boot.selected, undefined)
  assert.equal(state.boot.droppedChatId, undefined)
})

test('offline storage cleanup drops the mounted snapshot and pending reads until a new list is verified', async t => {
  const { access, auth, fresh, cache } = await setup(t)
  const pending = Promise.withResolvers<SavedHistory>()
  cache.read = () => pending.promise
  const selecting = access.select(chat)
  const before = access.snapshot()
  assert.ok(before.kind === 'local')
  access.cleared(before.snapshot)
  assert.equal(access.snapshot().kind, 'checking')
  pending.resolve(page)
  await selecting
  assert.equal(access.snapshot().kind, 'checking')
  auth.resolve(session)
  fresh.resolve(list)
  await setImmediate()
  const state = access.snapshot()
  assert.ok(state.kind === 'live')
  assert.equal(state.boot.selected, undefined)
  assert.equal(state.boot.droppedChatId, chat.chat_id)
  access.cleared(before.snapshot)
  await access.forget(before)
  assert.equal(access.snapshot(), state)
})
