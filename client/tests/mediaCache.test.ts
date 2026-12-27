import { test, type TestContext } from 'node:test'
import assert from 'node:assert/strict'
import { setImmediate } from 'node:timers/promises'
import type { Chat, ChatList, History, Message } from '../src/api/chat'
import type { ImageBytes } from '../src/api/transport/http'
import { CACHE_TTL } from '../src/storage/types.ts'
import { repository } from '../src/storage/repository.ts'
import { mediaController } from '../src/storage/mediaController.ts'
import { MiB, type MediaFiles, type MediaKey } from '../src/storage/mediaIndex.ts'
import { createCache } from '../src/storage/manager.ts'
import { sqlite } from './sqlite.ts'

const instant = Date.UTC(2026, 11, 27, 8)
const owner = { origin: 'https://test.invalid', sessionId: 'session', accountId: 'account' }
const chat: Chat = {
  chat_id: 'group', membership_id: 'member', kind: 'group', title: 'Группа', description: null, role: 'member',
  hidden: false, blocked: false, blocked_by_me: false, archived: false, muted: false, pinned_at: null,
  unread_count: 0, peer: null, members_count: 3, created_at: new Date(instant).toISOString(),
  last_read_seq: '1', last_event_seq: '1', last_message: null, avatar_id: 'a',
}
const message: Message = {
  message_id: 'photo', sender_id: 'sender', chat_id: chat.chat_id, text: 'Фото', created_at: chat.created_at,
  created_seq: '1', updated_seq: '1', content_version: 1, can_edit: true, can_delete: true, kind: 'photo',
  attachment: { asset_id: 'original', name: 'photo.png', size: 20, width: 10, height: 20, mime: 'image/png',
    has_preview: true, duration: null },
}
const history: History = { membership_id: 'member', snapshot_seq: '1', has_more: false, items: [message] }
const list: ChatList = { items: [chat], own_avatar_id: 'own' }
const member = { membershipId: 'member', chatId: 'group' }
const photo = { kind: 'photo', ...member, messageId: 'photo', assetId: 'original' } as const
const preview = { ...photo, kind: 'preview' } as const
const avatar = { ...member, kind: 'avatar', avatarId: 'a' } as const
const mine = { kind: 'avatar', chatId: '', membershipId: '', avatarId: 'own' } as const
const sticker = { kind: 'sticker', stickerId: 's', version: 1 } as const
const image: ImageBytes = { mime: 'image/png', data: new Uint8Array([5, 6, 7]).buffer }
const signal = new AbortController().signal

// Exercise actual SQL and the publication order with a deterministic file
// adapter. The simulator tests cover the native AES-GCM round trip.
function fakeFiles() {
  const sizes = new Map<string, number>()
  let counter = 0
  let bytes = 31
  const files: MediaFiles = {
    list: () => [...sizes.keys()],
    size: id => sizes.get(id) ?? 0,
    async seal() {
      const file = String(++counter)
      sizes.set(file, bytes)
      return { file, secret: 'test-' + file, bytes }
    },
    async open({ file, secret }) {
      assert.equal(secret, 'test-' + file)
      assert.ok(sizes.has(file))
      return image.data
    },
    remove(id) { sizes.delete(id) },
    purge() { sizes.clear() },
  }
  return { files, sizes, setBytes(n: number) { bytes = n } }
}

async function setup(t: TestContext) {
  const disk = fakeFiles()
  const db = sqlite()
  let now = instant
  const open = () => repository(db, undefined, disk.files, () => now)
  const repo = open()
  await repo.initialize('owner')
  await repo.saveList(list, now, new Map())
  await repo.saveHistory(chat, history, now)
  t.after(() => db.closeAsync())
  return { ...disk, db, repo, media: repo.media, open, advance(n: number) { now += n } }
}

test('encrypted index reopens by avatar revision, membership, asset, variant and sticker version', async t => {
  const { media, open, sizes, files } = await setup(t)
  for (const key of [preview, photo, avatar, mine, sticker]) await media.write(key, image, signal)
  assert.equal(sizes.size, 5)
  const repo = open()
  await repo.initialize('owner')
  for (const key of [preview, photo, avatar, mine, sticker]) assert.deepEqual(await repo.media.read(key), image)
  assert.equal(await media.has({ ...avatar, avatarId: 'b' }), false)
  assert.equal(await media.has({ ...preview, membershipId: 'another' }), false)
  assert.equal(await media.has({ ...preview, assetId: 'another' }), false)
  assert.equal(await media.has({ ...sticker, version: 2 }), false)
  assert.ok(await media.has({ ...sticker, version: undefined }))
  const usage = await media.usage()
  assert.equal(usage.sticker, 31)
  assert.equal(usage.avatar, 62)
  assert.equal(usage.photo, 31)
  assert.equal(usage.preview, 31)
  assert.equal(usage.limit, 1024 * MiB)
  assert.ok(usage.history > 0)
  files.open = async () => { throw new Error('bad tag') }
  assert.equal(await media.read(photo), undefined)
  assert.equal(sizes.size, 4)
})

test('old history media expires independently of the list and resumes only after catch-up', async t => {
  const { repo, media, advance } = await setup(t)
  await media.write(avatar, image, signal)
  await media.write(preview, image, signal)
  advance(CACHE_TTL - 1)
  const next = { ...chat, last_event_seq: '2' }
  await repo.saveList({ items: [next] }, instant + CACHE_TTL - 1, new Map())
  assert.ok(await media.has(preview))
  advance(1)
  assert.equal(await media.read(preview), undefined)
  assert.ok(await media.has(avatar))
  await repo.saveHistory(next, { ...history, snapshot_seq: '2' }, instant + CACHE_TTL)
  assert.ok(await media.has(preview))
  await repo.checkpoint(instant + CACHE_TTL, true)
  assert.equal(await media.has(avatar), false)
  assert.equal(await media.has(preview), false)
})

test('deleted attachments are revoked in the history transaction and physical removal resumes after a crash', async t => {
  const { repo, db, files, sizes, media, open } = await setup(t)
  await media.write(preview, image, signal)
  await media.write(photo, image, signal)
  const remove = files.remove
  files.remove = () => { throw new Error('locked') }
  const erased = { ...history, snapshot_seq: '2', items: [{ ...message, deleted_at: chat.created_at, text: '', updated_seq: '2' }] }
  await db.execAsync("CREATE TRIGGER reject_update BEFORE INSERT ON histories BEGIN SELECT RAISE(ABORT,'full'); END;")
  await assert.rejects(repo.saveHistory(chat, erased, instant))
  assert.ok(await media.has(preview))
  await db.execAsync('DROP TRIGGER reject_update')
  await repo.saveHistory(chat, erased, instant)
  assert.equal(await db.getFirstAsync('SELECT secret FROM media'), null)
  assert.equal(sizes.size, 2)
  await media.write(photo, image, signal)
  assert.equal(await media.has(photo), false)
  sizes.set('orphan', 4)
  files.remove = remove
  await open().initialize('owner')
  assert.equal(sizes.size, 0)
  assert.equal(await db.getFirstAsync('SELECT * FROM pending_removals'), null)
})

test('list removal, replaced avatars and stickers, and history resets evict just the affected files', async t => {
  const { media, repo, sizes } = await setup(t)
  for (const key of [preview, avatar, mine, sticker]) await media.write(key, image, signal)
  await repo.saveList({ items: [{ ...chat, avatar_id: 'new' }] }, instant, new Map())
  assert.equal(sizes.size, 2)
  await repo.saveHistory(chat, history, instant)
  assert.ok(await media.has(preview))
  await media.versions([{ version: 2, stickers: [{ sticker_id: 's' }] }])
  assert.equal(sizes.size, 1)
  await repo.dropHistory(chat)
  assert.equal(sizes.size, 0)
  await repo.saveHistory(chat, history, instant)
  await media.write(preview, image, signal)
  assert.equal(sizes.size, 1)
  await repo.saveList({ items: [{ ...chat, membership_id: 'rejoined' }] }, instant, new Map())
  assert.equal(sizes.size, 0)
})

test('cold launch reconciles names without statting every file and checks sizes before access and reporting', async t => {
  const { media, open, files, sizes } = await setup(t)
  await media.write(photo, image, signal)
  await media.write(avatar, image, signal)
  sizes.set('1', 17)
  sizes.set('2', 17)
  const size = files.size
  let calls = 0
  files.size = name => { calls++; return size(name) }
  const repo = open()
  await repo.initialize('owner')
  assert.equal(calls, 0)
  assert.equal(await repo.media.read(photo), undefined)
  assert.equal(calls, 1)
  assert.equal((await repo.media.usage()).avatar, 0)
  assert.equal(sizes.size, 0)
})

test('eviction uses ciphertext sizes, last use, missing files and retention independent of the access deadline', async t => {
  const { media, repo, setBytes, advance, sizes } = await setup(t)
  setBytes(100 * MiB)
  await media.configure({ limit: 256 * MiB, days: 7 })
  await media.write(photo, image, signal)
  advance(10)
  await media.write(avatar, image, signal)
  advance(10)
  await media.read(photo)
  advance(10)
  await media.write(preview, image, signal)
  assert.equal(await media.has(avatar), false)
  assert.ok(await media.has(photo))
  sizes.delete('1')
  assert.equal((await media.usage()).photo, 0)
  assert.ok(await media.has(preview))
  advance(7 * CACHE_TTL)
  assert.equal((await media.usage()).preview, 0)
  await assert.rejects(media.configure({ limit: -1, days: 7 }))
  const empty = await media.clear()
  assert.equal(empty.limit, 256 * MiB)
  assert.equal(empty.history, 0)
  assert.equal(await repo.restore(instant), undefined)
  assert.equal(await repo.read(chat), undefined)
})

test('concurrent consumers share one request, a cold reader cannot join it and clear fences late completion', async t => {
  const { files, sizes } = fakeFiles()
  const db = sqlite()
  const store = createCache({ open: async () => db, purge: async () => {} }, files)
  const cache = mediaController(store)
  cache.bind(owner)
  await store.bind(owner)
  t.after(() => store.bind(null))
  await store.saveList(owner, list, Date.now(), new Map())
  await store.saveHistory(owner, chat, history, Date.now())
  const response = Promise.withResolvers<ImageBytes>()
  let calls = 0
  const network = () => { calls++; return response.promise }
  const first = new AbortController()
  const a = cache.load(owner, photo, first.signal, network)
  const b = cache.load(owner, photo, signal, network)
  await setImmediate()
  first.abort()
  assert.equal(await cache.load(owner, photo, signal), undefined)
  assert.equal(calls, 1)
  response.resolve(image)
  assert.equal(await a, undefined)
  assert.deepEqual(await b, image)
  assert.equal(sizes.size, 1)
  assert.deepEqual(await cache.load(owner, photo, signal, network), image)
  assert.equal(calls, 1)
  const late = Promise.withResolvers<ImageBytes>()
  const c = cache.load(owner, preview, signal, () => late.promise)
  await setImmediate()
  await cache.clear(owner)
  late.resolve(image)
  assert.equal(await c, undefined)
  assert.equal(sizes.size, 0)
  assert.ok(cache.needsList())
  await store.saveHistory(owner, chat, history, Date.now())
  assert.equal(await store.read(owner, chat), undefined)
  cache.list({ ...owner, sessionId: 'stale' }, list)
  assert.ok(cache.needsList())
  cache.list(owner, list)
  await store.saveList(owner, list, Date.now(), new Map())
  assert.equal(cache.needsList(), false)
  await store.saveHistory(owner, chat, history, Date.now())
  assert.equal((await store.read(owner, chat))?.history.items[0].message_id, message.message_id)
  cache.bind(null)
  assert.equal(await cache.load(owner, photo, signal, network), undefined)
  assert.equal(calls, 1)
})

test('v1 databases upgrade transactionally without losing the list, deadline or continuous cursor', async t => {
  const { db, open } = await setup(t)
  // Recreate the state and histories-only schema from stages 1–3.
  await db.execAsync(`
    DROP TRIGGER remove_attachments; DROP TABLE media; DROP TABLE pending_removals;
    DROP TABLE media_preferences; PRAGMA user_version=1;
  `)
  const exec = db.execAsync
  db.execAsync = async sql => {
    await exec(sql)
    if (sql.includes('CREATE TABLE media')) throw new Error('interrupted migration')
  }
  await assert.rejects(open().initialize('owner'), /interrupted migration/)
  assert.equal((await db.getFirstAsync<{user_version: number}>('PRAGMA user_version'))?.user_version, 1)
  assert.equal(await db.getFirstAsync("SELECT name FROM sqlite_master WHERE name='media'"), null)
  db.execAsync = exec
  const migrated = open()
  await migrated.initialize('owner')
  assert.deepEqual(await migrated.restore(instant), { list, checkedAt: instant })
  assert.equal((await migrated.read(chat))?.history.snapshot_seq, history.snapshot_seq)
  await migrated.media.write(preview, image, signal)
  assert.equal(await migrated.media.has(preview), true)
})

test('incomplete or failed media commits leave the old asset readable, and no new orphan', async t => {
  const { db, media, sizes } = await setup(t)
  await media.write(avatar, image, signal)
  await db.execAsync("CREATE TRIGGER reject_media BEFORE INSERT ON media BEGIN SELECT RAISE(ABORT,'disk full'); END;")
  await assert.rejects(media.write(avatar, image, signal), /disk full/)
  assert.deepEqual([...sizes.keys()], ['1'])
  assert.deepEqual(await media.read(avatar), image)
})

test('membership changes cancel in-flight downloads and never publish their bytes for the next participation', async t => {
  const { files, sizes } = fakeFiles()
  const db = sqlite()
  const store = createCache({ open: async () => db, purge: async () => {} }, files)
  const cache = mediaController(store)
  await store.bind(owner)
  cache.bind(owner)
  t.after(() => store.bind(null))
  await store.saveList(owner, list, Date.now(), new Map())
  await store.saveHistory(owner, chat, history, Date.now())
  const response = Promise.withResolvers<ImageBytes>()
  let active: AbortSignal | undefined
  const job = cache.load(owner, photo, signal, request => { active = request; return response.promise })
  await setImmediate()
  assert.equal(active?.aborted, false)
  const changed = { items: [{ ...chat, membership_id: 'changed' }] }
  cache.list(owner, changed)
  assert.equal(active?.aborted, true)
  await store.saveList(owner, changed, Date.now(), new Map())
  response.resolve(image)
  assert.equal(await job, undefined)
  assert.equal(sizes.size, 0)
})

test('clearing cached content preserves the independent draft and scroll position', async t => {
  const { media, repo, sizes } = await setup(t)
  const { createDraftStore } = await import('../src/storage/draftsStore.ts')
  const store = createDraftStore({ open: async () => sqlite(), purge: async () => {} })
  await store.bind(owner)
  t.after(() => store.bind(null))
  await store.reconcile(owner, list)
  assert.ok(await store.save(owner, chat, { text: 'Текст', replyId: message.message_id }))
  await store.move(owner, chat, { id: message.message_id, offset: -8 })
  await media.write(preview, image, signal)
  await media.clear()
  assert.equal(await repo.read(chat), undefined)
  assert.equal(await repo.restore(instant), undefined)
  assert.equal(sizes.size, 0)
  assert.equal((await store.position(owner, chat))?.offset, -8)
  const saved = await store.read(owner, chat)
  assert.ok(saved && saved !== 'unavailable')
  assert.equal(saved.text, 'Текст')
  assert.equal(saved.replyId, message.message_id)
})
