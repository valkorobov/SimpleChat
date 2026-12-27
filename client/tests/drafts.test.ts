import assert from 'node:assert/strict'
import { existsSync, mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test, type TestContext } from 'node:test'
import type { Chat, History, Message } from '../src/api/chat'
import { createDraftStore } from '../src/storage/draftsStore.ts'
import { drafts as browser } from '../src/storage/drafts.web.ts'
import { repository, type Database } from '../src/storage/repository.ts'
import { draftBuffer, restorePosition, SAVE_DELAY } from '../src/sync/drafts.ts'
import { currentMentions } from '../src/sync/mentions.ts'
import { preview, ReplyCache } from '../src/sync/replies.ts'
import { sqlite } from './sqlite.ts'

const owner = { origin: 'https://test.invalid', sessionId: 'session', accountId: 'me' }
const chat: Chat = {
  chat_id: 'a', membership_id: 'one', kind: 'group', title: 'Группа', role: 'member',
  members_count: 2, hidden: false, blocked: false, blocked_by_me: false, archived: false, muted: false,
  created_at: '2026-02-01T10:00:00Z', peer: null, description: null, pinned_at: null,
  unread_count: 1, last_read_seq: '1', last_event_seq: '2', last_message: null,
}
const other = { ...chat, chat_id: 'b', membership_id: 'two' }
const list = { items: [chat, other] }
const value = { text: '🌼 @alex привет', mentions: [{ account_id: 'alex', start: 2, end: 7 }], replyId: 'm1' }
const anchor = { id: 'm1', offset: -18.5 }
const rows = ['1', '2'].map(seq => ({
  chat_id: chat.chat_id, sender_id: 'alex', message_id: 'm' + seq, kind: 'text', text: 'Оригинал',
  created_at: chat.created_at, created_seq: seq, updated_seq: seq, content_version: 1,
  can_edit: false, can_delete: false,
} satisfies Message))
const history: History = { membership_id: chat.membership_id, items: rows, snapshot_seq: '2', has_more: false }

async function setup(t: TestContext) {
  const dir = mkdtempSync(join(tmpdir(), 'simplechat-drafts-'))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  const file = join(dir, 'drafts.sqlite')
  let db: Database
  const driver = {
    async open(_binding: string, create: boolean) {
      if (!create && !existsSync(file)) return
      db = sqlite(file)
      return db
    },
    async purge() { rmSync(file, { force: true }) },
  }
  const store = createDraftStore(driver)
  await store.bind(owner)
  await store.reconcile(owner, list)
  return { store, driver, get db() { return db }, file }
}

test('restart restores only the anchor offline and the explicit draft fields after revalidation', async t => {
  const storage = await setup(t)
  const { store, driver } = storage
  const supplied = { ...value, quote: 'private', media: { asset_id: 'upload' }, url: 'file:///picker', command: 'secret' }
  assert.ok(await store.save(owner, chat, supplied))
  await store.move(owner, chat, anchor)
  const raw = await storage.db.getFirstAsync<{ draft: string }>('SELECT draft FROM entries')
  assert.deepEqual(JSON.parse(raw!.draft), value)
  await storage.db.closeAsync()
  const restarted = createDraftStore(driver)
  await restarted.bind(owner)
  assert.equal(await restarted.read(owner, chat), 'unavailable')
  assert.deepEqual(await restarted.position(owner, chat), anchor)
  assert.equal(await restarted.save(owner, chat, { text: 'offline' }), false)
  await restarted.reconcile(owner, list)
  assert.deepEqual(await restarted.read(owner, chat), value)
  await restarted.move(owner, chat)
  assert.equal(await restarted.position(owner, chat), undefined)
  assert.deepEqual(await restarted.read(owner, chat), value)
  await restarted.move(owner, chat, anchor)
  await restarted.save(owner, chat)
  assert.equal(await restarted.read(owner, chat), undefined)
  assert.deepEqual(await restarted.position(owner, chat), anchor)
  await restarted.bind(null)
  assert.equal(existsSync(storage.file), false)
})

test('membership replacement invalidates pending writes and purges both columns, even for an unopened chat', async t => {
  const { store } = await setup(t)
  await store.save(owner, chat, value)
  await store.move(owner, chat, anchor)
  await store.save(owner, other, value)
  const pending = store.save(owner, chat, { text: 'late' })
  const reading = store.read(owner, chat)
  const rejoined = { ...chat, membership_id: 'new' }
  await store.reconcile(owner, { items: [rejoined] })
  assert.equal(await pending, false)
  assert.equal(await reading, 'unavailable')
  assert.equal(await store.save(owner, chat, value), false)
  assert.equal(await store.read(owner, rejoined), undefined)
  assert.equal(await store.position(owner, rejoined), undefined)
  await store.reconcile(owner, list)
  assert.equal(await store.read(owner, chat), undefined)
  assert.equal(await store.position(owner, chat), undefined)
  assert.equal(await store.read(owner, other), undefined)
  await store.bind(null)
})

test('rotation within one session keeps drafts while changing server cancels old work and wipes the key', async t => {
  const { store, file } = await setup(t)
  await store.save(owner, chat, value)
  await store.bind({ ...owner })
  assert.deepEqual(await store.read(owner, chat), value)
  const late = store.save(owner, chat, value)
  const switched = { ...owner, origin: 'https://another.invalid' }
  await store.bind(switched)
  assert.equal(await late, false)
  assert.equal(existsSync(file), false)
  await store.reconcile(switched, list)
  assert.equal(await store.read(switched, chat), undefined)
  assert.equal(await store.save(owner, chat, value), false)
  await store.bind(null)
})

test('a failed draft write is reported and retried without losing unrelated drafts', async t => {
  const storage = await setup(t)
  const { store } = storage
  await store.save(owner, other, value)
  await storage.db.execAsync("CREATE TRIGGER reject BEFORE INSERT ON entries BEGIN SELECT RAISE(ABORT,'disk full'); END;")
  const results: boolean[] = []
  const buffer = draftBuffer((chat, draft) => store.save(owner, chat, draft), (_, ok) => results.push(ok))
  await buffer.update(chat, value, true)
  assert.deepEqual(results, [false])
  assert.deepEqual(await store.read(owner, other), value)
  await storage.db.execAsync('DROP TRIGGER reject')
  await buffer.flush(chat.membership_id)
  assert.deepEqual(results, [false, true])
  assert.deepEqual(await store.read(owner, chat), value)
  await store.bind(null)
})

test('typing is coalesced, switching flushes, and a delayed write cannot reinstate a queued message', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const writes: (string | undefined)[] = []
  const first = Promise.withResolvers<boolean>()
  const results: boolean[] = []
  const buffer = draftBuffer(async (_, draft) => {
    writes.push(draft?.text)
    return writes.length === 1 ? first.promise : true
  }, (_, ok) => results.push(ok))
  buffer.update(chat, { text: 'one' })
  buffer.update(chat, { text: 'two' })
  t.mock.timers.tick(SAVE_DELAY - 1)
  assert.deepEqual(writes, [])
  t.mock.timers.tick(1)
  assert.deepEqual(writes, ['two'])
  buffer.update(chat, value)
  await buffer.update(chat, undefined, true)
  first.resolve(false)
  buffer.update(other, { text: 'other' })
  buffer.flushAll()
  await buffer.flush(other.membership_id)
  buffer.update(chat, { text: 'forgotten' })
  buffer.forget(chat.membership_id)
  t.mock.timers.tick(5 * SAVE_DELAY)
  assert.deepEqual(writes, ['two', undefined, 'other'])
  assert.deepEqual(results, [true, true])
})

test('a late successful write and failed clear block handoff until the stored version is removed', async t => {
  const storage = await setup(t)
  const { store, db } = storage
  await db.execAsync(`CREATE TRIGGER reject_clear BEFORE UPDATE OF draft ON entries
    WHEN NEW.draft IS NULL BEGIN SELECT RAISE(ABORT,'disk full'); END;`)
  const writing = Promise.withResolvers<void>()
  const resume = Promise.withResolvers<void>()
  const run = db.runAsync
  db.runAsync = async (sql, ...args) => {
    if (sql.startsWith('INSERT INTO entries')) {
      writing.resolve()
      await resume.promise
    }
    return run(sql, ...args)
  }
  const buffer = draftBuffer((chat, draft) => store.save(owner, chat, draft), () => {})
  const late = buffer.update(chat, value, true)
  await writing.promise
  const handoff = buffer.consume(chat)
  resume.resolve()
  await late
  assert.equal(await handoff, false)
  assert.deepEqual(await store.read(owner, chat), value)
  await storage.db.execAsync('DROP TRIGGER reject_clear')
  assert.equal(await buffer.consume(chat), true)
  assert.equal(await store.read(owner, chat), undefined)
  await store.bind(null)
})

test('unavailable storage permits sending only when no previous draft is known', async () => {
  const buffer = draftBuffer(async () => false, () => {})
  assert.equal(await buffer.consume(chat), true)
  buffer.restored(chat.membership_id)
  assert.equal(await buffer.consume(chat), false)
  assert.equal(await buffer.consume(other), true)
})

test('restoring a reply ID requires the verified original or fresh context, never a nested quote alone', () => {
  const replies = new ReplyCache()
  const child = { ...rows[1], reply_to: preview(rows[0]) }
  replies.restoreDraft(value.replyId)
  replies.resolve([child])
  replies.confirmDraft([child])
  assert.equal(replies.get(value.replyId), undefined)
  assert.deepEqual(replies.missing(), [value.replyId])
  const replacement = replies.prepareReset()({ ...history, items: [child], has_more: true })
  replies.confirmDraft(replacement.items)
  assert.equal(replies.get(value.replyId), undefined)
  assert.deepEqual(replies.missing(), [value.replyId])
  replies.confirmDraft(rows)
  assert.deepEqual(replies.get(value.replyId), preview(rows[0]))
})

test('clearing history and replacing a snapshot retain draft text and require a fresh reply target', async t => {
  const { store } = await setup(t)
  await store.save(owner, chat, value)
  const historyDB = sqlite()
  const cache = repository(historyDB)
  await cache.initialize('independent')
  await cache.saveList(list, Date.now(), new Map())
  await cache.saveHistory(chat, history, Date.now())
  await cache.dropHistory(chat)
  await historyDB.closeAsync()
  assert.deepEqual(await store.read(owner, chat), value)
  const replies = new ReplyCache()
  replies.draft = value.replyId
  replies.resolve(rows)
  assert.ok(replies.get(value.replyId))
  replies.prepareReset()({ ...history, items: [rows[1]], has_more: true })
  assert.equal(replies.draft, value.replyId)
  assert.deepEqual(replies.missing(), [value.replyId])
  replies.observe([{ ...rows[0], text: '', updated_seq: '3', deleted_at: chat.created_at }])
  assert.ok('deleted_at' in replies.get(value.replyId)!)
  assert.deepEqual(await store.read(owner, chat), value)
  await store.bind(null)
})

test('a restored mention must still reference the selected account and exact Unicode range', () => {
  const alex = { account_id: 'alex', username: 'alex' }
  assert.deepEqual(currentMentions(value, [alex]), value.mentions)
  assert.deepEqual(currentMentions(value, [{ ...alex, username: 'changed' }]), [])
  assert.deepEqual(currentMentions(value, [{ ...alex, account_id: 'other' }]), [])
  assert.deepEqual(currentMentions({ ...value, text: '🌼 @alex2' }, [alex]), [])
})

test('scroll restoration respects the current reading position and never requests unavailable rows', () => {
  const positions = new Map()
  restorePosition(positions, chat, history, owner.accountId, anchor)
  assert.deepEqual(positions.get('one'), anchor)
  restorePosition(positions, chat, history, owner.accountId, { id: 'm2', offset: 2 })
  assert.deepEqual(positions.get('one'), anchor)
  positions.clear()
  const old = { id: 'evicted', offset: -15 }
  restorePosition(positions, chat, history, owner.accountId, old)
  assert.deepEqual(positions.get('one'), { id: 'm2', offset: 0 })
  positions.clear()
  restorePosition(positions, { ...chat, unread_count: 0 }, history, owner.accountId, old)
  restorePosition(positions, { ...chat, last_event_seq: '3' }, history, owner.accountId, old)
  restorePosition(positions, { ...chat, membership_id: 'new' }, history, owner.accountId, anchor)
  assert.equal(positions.size, 0)
})

test('web cannot persist drafts or anchors', async () => {
  await browser.bind(owner)
  await browser.reconcile(owner, list)
  assert.equal(await browser.save(owner, chat, value), false)
  await browser.move(owner, chat, anchor)
  assert.equal(await browser.read(owner, chat), undefined)
  assert.equal(await browser.position(owner, chat), undefined)
})
