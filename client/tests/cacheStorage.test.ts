import assert from 'node:assert/strict'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { sqlite } from './sqlite.ts'
import test from 'node:test'
import type { Chat, ChatList, History, Message } from '../src/api/chat'
import { createCache, unlock } from '../src/storage/manager.ts'
import { repository } from '../src/storage/repository.ts'
import { outgoingStatus } from '../src/sync/read.ts'
import { validList } from '../src/sync/validList.ts'
import { validSnapshot, validHistory } from '../src/sync/validHistory.ts'
import { CACHE_TTL } from '../src/storage/types.ts'
import { cache as browser } from '../src/storage/cache.web.ts'

const now = Date.parse('2026-12-27T00:00:00Z')
const owner = { origin: 'https://one.test', sessionId: 'session', accountId: 'account' }
const chat: Chat = {
  chat_id: 'a', membership_id: 'first', kind: 'group', title: 'Группа', description: null, role: 'member',
  hidden: false, blocked: false, blocked_by_me: false, archived: false, muted: false, pinned_at: null,
  unread_count: 0, peer: null, members_count: 3, created_at: new Date(now).toISOString(),
  last_read_seq: '1', last_event_seq: '1', last_message: null,
}
const other: Chat = { ...chat, chat_id: 'b', membership_id: 'other', archived: true }
const list: ChatList = { items: [chat, other] }
const hints = new Map<string, string>()
function message(seq: string, target = chat): Message {
  return {
    message_id: 'message' + seq, chat_id: target.chat_id, sender_id: 'sender',
    created_seq: seq, updated_seq: seq, created_at: target.created_at,
    content_version: 1, kind: 'text', text: 'Привет', can_edit: true, can_delete: true,
  }
}
function page(target = chat, seq = target.last_event_seq): History {
  return { membership_id: target.membership_id, items: [message(seq, target)], has_more: false, snapshot_seq: seq }
}

test('saved messages keep a single private membership in the cache without read marks', async () => {
  const saved: Chat = { ...other, kind: 'saved', title: 'Избранное', members_count: 1 }
  const snapshot = { items: [chat, saved] }
  assert.ok(validList(snapshot))
  for (const invalid of [{ role: 'owner' }, { unread_count: 1 }, { members_count: 2 }, { muted: true },
    { hidden: true }, { blocked: true }, { read_receipts: [{ after_seq: '0', through_seq: '1' }] }] as Partial<Chat>[]) {
    assert.equal(validList({ items: [{ ...saved, ...invalid }] }), false)
  }
  assert.equal(validList({ items: [saved, { ...saved, chat_id: 'c', membership_id: 'third' }] }), false)
  assert.equal(outgoingStatus(saved, message('1', saved), 'sender'), undefined)
  const { store } = await setup()
  await store.saveList(snapshot, now, hints)
  await store.saveHistory(saved, page(saved), now)
  assert.deepEqual(await store.restore(now + 1), { list: snapshot, checkedAt: now })
  assert.equal((await store.read(saved))?.history.items[0].text, 'Привет')
})

async function setup() {
  const db = sqlite()
  const store = repository(db)
  await store.initialize('binding')
  await store.saveList(list, now, hints)
  await store.saveHistory(chat, page(), now)
  return { db, store }
}

test('only a complete ordered snapshot can authorize local history, receipts cannot advance its cursor', () => {
  const first = page()
  assert.ok(validSnapshot(first, chat.chat_id))
  assert.equal(validSnapshot(first, other.chat_id), false)
  assert.equal(validSnapshot({ ...first, snapshot_seq: '1.0' }, chat.chat_id), false)
  assert.equal(validSnapshot({ ...first, items: [], has_more: true }, chat.chat_id), false)
  assert.equal(validSnapshot({ ...first, items: [message('1'), message('1')] }, chat.chat_id), false)
  const receipt = { ...first, items: [message('1'), message('2')] }
  assert.ok(validHistory(receipt, chat))
  assert.equal(validSnapshot(receipt, chat.chat_id), false)
})

test('SQLCipher is mandatory and a wrong installation or owner cannot reuse a database', async () => {
  const db = sqlite()
  await assert.rejects(unlock(db, 'a'.repeat(64)), /Encrypted storage unavailable/)
  assert.equal(await db.getFirstAsync('SELECT name FROM sqlite_master'), null)
  const store = repository(db)
  await store.initialize('original')
  await assert.rejects(store.initialize('another'), /owner/)
  await db.execAsync('PRAGMA user_version=9')
  await assert.rejects(store.initialize('original'), /schema/)
  await db.closeAsync()
})

test('a process restart recovers only explicit list and message fields, with exact 64-bit cursors', async t => {
  const dir = mkdtempSync(join(tmpdir(), 'simplechat-storage-'))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  const file = join(dir, 'history.sqlite')
  const first = sqlite(file)
  const store = repository(first)
  await store.initialize('owner')
  const large = { ...chat, last_event_seq: '9007199254740993' }
  const supplied: ChatList = { items: [large], capabilities: { replies: true }, system: {
    kind: 'system', key: 'security', unread_count: 7,
    last_event: { id: 8, kind: 'login', count: 1, created_at: chat.created_at },
  } }
  await store.saveList(supplied, now, hints)
  const fileMessage = { ...message(large.last_event_seq), kind: 'photo' as const, attachment: {
    asset_id: 'asset', name: 'Фото', mime: 'image/png', size: 125, has_preview: true, height: 10,
    width: 10, duration: null, url: 'https://one.test/private', headers: { Authorization: 'secret' },
  } }
  await store.saveHistory(large, { ...page(large), items: [message('9007199254740992'), fileMessage] }, now)
  await first.closeAsync()
  const second = sqlite(file)
  const reopened = repository(second)
  await reopened.initialize('owner')
  assert.deepEqual(await reopened.restore(now + 1), { list: { items: [large] }, checkedAt: now })
  const history = (await reopened.read(large))!.history
  assert.equal(history.snapshot_seq, large.last_event_seq)
  assert.deepEqual(history.items.map(row => row.created_seq), ['9007199254740992', '9007199254740993'])
  assert.equal(history.items[1].attachment?.asset_id, 'asset')
  assert.equal(history.items[1].can_edit, false)
  assert.equal(history.items[1].can_delete, false)
  assert.doesNotMatch(JSON.stringify(history), /secret|Authorization|private/)
  await second.closeAsync()
})

test('forwarding cache keeps only authorship and marks older windows for a fresh snapshot', async () => {
  const { db, store } = await setup()
  const row: Message = { ...message('1'), forwarded_from: { author_display_name: 'Лена' } }
  Object.assign(row.forwarded_from!, { group_title: 'Секрет', origin_message: 'original' })
  await store.saveHistory(chat, { ...page(), items: [row] }, now)
  const saved = await store.read(chat)
  assert.deepEqual(saved?.history.items[0].forwarded_from, { author_display_name: 'Лена' })
  assert.equal(saved?.refreshHeaders, undefined)
  await db.runAsync("UPDATE histories SET body=json_remove(body, '$.forward_headers')")
  assert.equal((await store.read(chat))?.refreshHeaders, true)
  await db.closeAsync()
})

test('voice history survives a restart with waveform but without the local recording or source URL', async () => {
  const db = sqlite()
  const store = repository(db)
  await store.initialize('owner')
  await store.saveList({ items: [chat] }, now, hints)
  const attachment = { asset_id: 'asset', name: 'voice.m4a', mime: 'audio/mp4', duration: 2.5,
    size: 125, has_preview: false, height: null, width: null, voice: true, waveform: Array(48).fill(7) }
  const row: Message = { ...message('1'), text: '', kind: 'file', attachment: { ...attachment } }
  Object.assign(row.attachment!, { uri: 'local', url: 'private', transcription: 'private voice' })
  Object.assign(row, { transcription: { state: 'ready', text: 'private voice' } })
  await store.saveHistory(chat, { ...page(), items: [row] }, now)
  const reopened = repository(db)
  await reopened.initialize('owner')
  const restored = (await reopened.read(chat))?.history.items[0]
  assert.deepEqual(restored?.attachment, attachment)
  assert.doesNotMatch(JSON.stringify(restored), /private voice|transcription/)
  await db.closeAsync()
})

test('offline grants expire at 24h and survive neither backwards time nor an explicit lock', async () => {
  const { db, store } = await setup()
  assert.deepEqual(await store.restore(now + CACHE_TTL - 1), { list, checkedAt: now })
  assert.equal(await store.restore(now + CACHE_TTL), 'expired')
  assert.equal(await repository(db).restore(now + 1), 'expired')
  assert.equal(await store.read(chat), undefined)
  await store.saveList(list, now + 10, hints)
  assert.equal((await store.read(chat))?.checkedAt, now + 10)
  await store.checkpoint(now + 55)
  assert.equal(await store.restore(now + 40), 'expired')
  assert.equal(await store.restore(now + 60), 'expired')
  await store.saveList(list, now + 70, hints)
  assert.deepEqual(await store.restore(now + 71), { list, checkedAt: now + 70 })
  await store.checkpoint(now + 72, true)
  assert.equal(await store.restore(now + 73), 'expired')
  await store.saveList(list, now + 74, hints)
  assert.equal(await store.restore(NaN), 'expired')
  await db.closeAsync()
})

test('malformed memberships and read receipt spans never count as a complete list', () => {
  for (const receipts of [null, {}, false, [null], [''], [{ after_seq: 'z', through_seq: '4' }],
    [{ after_seq: '0', through_seq: '2' }], [{ after_seq: '0', through_seq: '1' }, { after_seq: '0', through_seq: '1' }],
    [{ after_seq: '9007199254740993', through_seq: '9007199254740992' }]]) {
    assert.equal(validList({ items: [{ ...chat, read_receipts: receipts }] } as ChatList), false)
  }
  assert.equal(validList({ items: [{ ...chat, last_read_seq: '4' }] }), false)
  assert.equal(validList({ items: [chat, { ...other, membership_id: chat.membership_id }] }), false)
  assert.equal(validList({ items: [{ ...chat, kind: 'direct', peer: null }] }), false)
  assert.equal(validList({ items: [{ ...chat, kind: 'direct', peer: {
    account_id: 'p', username: 'peer', display_name: 'Peer',
  }, read_receipts: [{ after_seq: '0', through_seq: '1' }] }] }), true)
})

test('only a verified list and up-to-date histories extend their individual deadlines', async () => {
  const { db, store } = await setup()
  await store.saveHistory(other, page(other), now)
  await store.saveList({ items: [chat, chat] }, now + 1, hints)
  assert.deepEqual(await store.restore(now + 1), { list, checkedAt: now })
  await store.saveList(list, now + 2, new Map([[chat.chat_id, '3']]))
  assert.equal((await store.read(chat))?.checkedAt, now)
  assert.equal((await store.read(other))?.checkedAt, now + 2)
  const newer = { ...chat, last_event_seq: '3' }
  await store.saveList({ items: [newer, other] }, now + 3, hints)
  await store.saveHistory(chat, page(chat, '2'))
  assert.equal((await store.read(chat))?.checkedAt, now)
  await store.saveHistory(chat, page(chat, '3'), now + 4)
  const final = (await store.read(chat))!
  assert.equal(final.history.snapshot_seq, '3')
  assert.equal(final.checkedAt, now + 4)
  await store.saveHistory(chat, page(), now + 5)
  assert.deepEqual(await store.read(chat), final)
  await db.closeAsync()
})

test('after expiry a verified newer list preserves the old cursor only for online catch-up', async () => {
  const { db, store } = await setup()
  const expired = now + CACHE_TTL
  assert.equal(await store.restore(expired), 'expired')
  assert.equal(await store.read(chat), undefined)
  const newer = { ...chat, last_event_seq: '3' }
  await store.saveList({ items: [newer] }, expired + 1, hints)
  const stale = (await store.read(newer))!
  assert.equal(stale.checkedAt, 0)
  assert.equal(stale.history.snapshot_seq, '1')
  const partial = { ...stale.history, snapshot_seq: '2', items: [...stale.history.items, message('2')] }
  await store.saveHistory(newer, partial)
  assert.equal((await store.read(newer))?.checkedAt, 0)
  await store.saveHistory(newer, { ...partial, snapshot_seq: '3', items: [...partial.items, message('3')] }, expired + 3)
  const refreshed = (await store.read(newer))!
  assert.equal(refreshed.checkedAt, expired + 3)
  assert.deepEqual(refreshed.history.items.map(row => row.created_seq), ['1', '2', '3'])
  await db.closeAsync()
})

test('unopened and rejoined memberships are removed atomically; delayed writes cannot recreate them', async () => {
  const { db, store } = await setup()
  await store.saveHistory(other, page(other), now)
  const rejoined = { ...chat, membership_id: 'new' }
  await store.saveList({ items: [rejoined] }, now + 5, hints)
  await store.saveHistory(chat, page(), now + 10)
  await store.saveHistory(other, page(other), now + 10)
  assert.equal(await db.getFirstAsync('SELECT id FROM histories'), null)
  await store.saveHistory(rejoined, page(rejoined), now + 15)
  await store.dropHistory(chat)
  assert.equal(await store.read(chat), undefined)
  assert.equal((await store.read(rejoined))?.history.membership_id, 'new')
  await store.saveList({ items: [{ ...rejoined, last_event_seq: '0', last_read_seq: '0' }] }, now + 20, hints)
  await store.saveHistory(rejoined, page(rejoined), now + 21)
  assert.equal(await store.read(rejoined), undefined)
  await db.closeAsync()
})

test('a failed transaction leaves both the previous cursor and messages intact', async () => {
  const { db, store } = await setup()
  await db.execAsync(`CREATE TRIGGER reject_update BEFORE INSERT ON histories BEGIN SELECT RAISE(ABORT,'disk full'); END;`)
  await assert.rejects(store.saveHistory(chat, page(chat, '2'), now + 1), /disk full/)
  assert.equal((await store.read(chat))?.history.items[0].text, 'Привет')
  assert.equal((await store.read(chat))?.history.snapshot_seq, '1')
  await db.execAsync(`CREATE TRIGGER reject_list BEFORE UPDATE OF listing ON state BEGIN SELECT RAISE(ABORT,'disk full'); END;`)
  await assert.rejects(store.saveList({ items: [] }, now + 2, hints), /disk full/)
  assert.equal((await store.read(chat))?.checkedAt, now)
  assert.deepEqual(await store.restore(now + 2), { list, checkedAt: now })
  await db.closeAsync()
})

test('a list tombstone immediately clears cached text, attachment and quote, without moving the cursor', async () => {
  const { db, store } = await setup()
  const original: Message = { ...message('1'), kind: 'photo', attachment: {
    asset_id: 'private-image', name: 'Фото', mime: 'image/png', size: 125, has_preview: true, height: 10,
    width: 10, duration: null,
  } }
  const reply = { ...message('2'), text: 'Ответ', reply_to: { ...original } }
  await store.saveHistory(chat, { ...page(chat, '2'), items: [original, reply] }, now)
  const last = { ...original, deleted_at: chat.created_at }
  await store.saveList({ items: [{ ...chat, last_event_seq: '3', last_message: last }] }, now + 1, hints)
  const saved = (await store.read(chat))!
  assert.equal(saved.checkedAt, now)
  assert.equal(saved.history.snapshot_seq, '2')
  assert.equal(saved.history.items[0].text, '')
  assert.equal(saved.history.items[0].attachment, undefined)
  assert.ok(saved.history.items[1].reply_to && 'deleted_at' in saved.history.items[1].reply_to)
  assert.doesNotMatch(JSON.stringify(await db.getAllAsync('SELECT body FROM histories')), /Привет|private-image/)
  assert.doesNotMatch(JSON.stringify(await store.restore(now + 2)), /Привет|private-image/)
  await db.closeAsync()
})

test('an event can scrub a cached preview and nested quote before the next list request', async () => {
  const { db, store } = await setup()
  const original = message('1')
  await store.saveList({ items: [{ ...chat, last_message: original }] }, now + 1, hints)
  const deletion = { ...original, text: '', updated_seq: '3', deleted_at: chat.created_at }
  const reply = { ...message('2'), text: 'Ответ', reply_to: { ...original } }
  await store.saveHistory(chat, { ...page(chat, '3'), items: [deletion, reply] }, now + 2)
  assert.doesNotMatch(JSON.stringify(await store.read(chat)), /Привет/)
  assert.doesNotMatch(JSON.stringify(await store.restore(now + 3)), /Привет/)
  await db.closeAsync()
})

test('eviction retains a continuous tail, removes cursor with its rows and respects recent reads', async () => {
  const { db, store } = await setup()
  await store.saveHistory(chat, { ...page(chat, '510'), items: Array.from({ length: 510 }, (_, i) => message(String(i + 1))) }, now)
  const saved = (await store.read(chat))!
  assert.equal(saved.history.items.length, 500)
  assert.equal(saved.history.items[0].created_seq, '11')
  assert.equal(saved.history.has_more, true)
  await store.dropHistory(chat)
  await store.saveHistory(chat, page(), now)
  await store.saveHistory(other, page(other), now)
  const third = { ...other, chat_id: 'c', membership_id: 'third' }
  await store.saveList({ items: [chat, other, third] }, now + 1, hints)
  const existing = (await db.getFirstAsync<{ cost: number }>('SELECT sum(bytes) cost FROM histories'))!.cost
  await store.read(chat)
  await repository(db, existing).saveHistory(third, page(third), now + 1)
  assert.equal(await store.read(other), undefined)
  assert.ok(await store.read(chat))
  assert.ok(await store.read(third))
  await db.execAsync("UPDATE histories SET body='invalid' WHERE id='a'")
  assert.equal(await store.read(chat), undefined)
  assert.ok(await store.read(third))
  await db.closeAsync()
})

test('rebind cancels delayed work, wipes once and refuses old writes even on a different server', async () => {
  let purges = 0
  let opened = 0
  const cache = createCache({ open: async () => { opened++; return sqlite() }, purge: async () => { purges++ } })
  await cache.bind(owner)
  await cache.saveList(owner, list, now, hints)
  await cache.saveHistory(owner, chat, page(), now)
  await cache.bind({ ...owner })
  assert.ok(await cache.read(owner, chat))
  const pending = cache.read(owner, chat)
  const second = { ...owner, origin: 'https://two.test' }
  const switched = cache.bind(second)
  assert.equal(await pending, undefined)
  await switched
  await cache.saveList(owner, list, now + 1, hints)
  assert.equal(opened, 1)
  assert.equal(purges, 1)
  await cache.bind(null)
  assert.equal(purges, 2)
  assert.equal(await cache.restore(owner, now + 1), undefined)
})

test('failed revocation prevents offline reads until the disk is wiped and a new list verified', async () => {
  const db = sqlite()
  let attempts = 0
  const cache = createCache({
    open: async () => attempts ? sqlite() : db,
    purge: async () => { if (!attempts++) throw new Error('device locked') },
  })
  await cache.bind(owner)
  await cache.saveList(owner, list, now, hints)
  await db.execAsync(`CREATE TRIGGER reject_list BEFORE UPDATE OF listing ON state BEGIN SELECT RAISE(ABORT,'disk full'); END;`)
  await cache.saveList(owner, { items: [] }, now + 1, hints)
  assert.equal(await cache.restore(owner, now + 2), undefined)
  await cache.saveList(owner, { items: [] }, now + 3, hints)
  assert.equal(attempts, 2)
  assert.deepEqual(await cache.restore(owner, now + 4), { list: { items: [] }, checkedAt: now + 3 })
  await cache.bind(null)
})

test('switching sessions during a cold open fences the pending read before exposing any rows', async () => {
  let release!: () => void
  let opening!: () => void
  const resume = new Promise<void>(resolve => { release = resolve })
  const pending = new Promise<void>(resolve => { opening = resolve })
  let purged = false
  const cache = createCache({
    open: async binding => {
      if (purged) return
      const db = sqlite()
      const store = repository(db)
      await store.initialize(binding)
      await store.saveList(list, now, hints)
      opening()
      await resume
      return db
    },
    purge: async () => { purged = true },
  })
  await cache.bind(owner)
  const first = cache.restore(owner, now + 1)
  await pending
  const next = { ...owner, sessionId: 'rotated-session' }
  const switched = cache.bind(next)
  release()
  assert.equal(await first, undefined)
  await switched
  assert.equal(purged, true)
  assert.equal(await cache.restore(next, now + 2), undefined)
})

test('a locked Keychain does not destroy a valid database, but logout still awaits cleanup', async () => {
  let purges = 0
  let locked = true
  let finish!: () => void
  const release = new Promise<void>(resolve => { finish = resolve })
  const cache = createCache({
    open: async () => {
      if (locked) throw new Error('device locked')
      return sqlite()
    },
    purge: async () => { purges++; await release },
  })
  await cache.bind(owner)
  assert.equal(await cache.restore(owner, now), undefined)
  assert.equal(purges, 0)
  locked = false
  await cache.saveList(owner, list, now, hints)
  assert.deepEqual(await cache.restore(owner, now + 1), { list, checkedAt: now })
  let loggedOut = false
  const initial = cache.bind(null)
  const logout = cache.bind(null).then(() => { loggedOut = true })
  assert.equal(await cache.restore(owner, now + 2), undefined)
  assert.equal(loggedOut, false)
  finish()
  await Promise.all([initial, logout])
  assert.equal(purges, 1)
  assert.equal(loggedOut, true)
})

test('the browser adapter can never reopen private data', async () => {
  await browser.bind(owner)
  await browser.saveList(owner, list, now, hints)
  await browser.saveHistory(owner, chat, page(), now)
  assert.equal(await browser.restore(owner, now), undefined)
  assert.equal(await browser.read(owner, chat), undefined)
})
