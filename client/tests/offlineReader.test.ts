import assert from 'node:assert/strict'
import test from 'node:test'
import type { Chat, ChatList, History, Message } from '../src/api/chat'
import type { ImageBytes } from '../src/api/transport/http'
import { attachmentKey, avatarKey, resolveImage } from '../src/features/media/images.ts'
import { local, savedAttachment, savedChats, savedPhoto, savedSelection } from '../src/features/offline/content.ts'

const created = '2026-12-27T13:02:00Z'
const direct: Chat = {
  kind: 'direct', chat_id: 'a', membership_id: 'a1', title: 'Пётр',
  peer: { username: 'petya', account_id: 'other', display_name: 'Пётр' },
  role: 'member', description: null, members_count: 2, created_at: created,
  archived: false, pinned_at: null, hidden: false, blocked: false, blocked_by_me: false, muted: false,
  unread_count: 1, last_event_seq: '10', last_read_seq: '9',
  last_message: { message_id: 'a10', sender_id: 'other', text: 'Встречаемся в субботу', created_at: created, created_seq: '10' },
}
const archived: Chat = { ...direct, kind: 'group', peer: null, title: 'Театр', archived: true,
  chat_id: 'b', membership_id: 'b2', last_message: null }
const hidden: Chat = { ...direct, hidden: true, chat_id: 'c', membership_id: 'c3' }
const list: ChatList = {
  items: [archived, hidden, direct],
  system: { key: 'security', kind: 'system', last_event: { id: 5, count: 1, created_at: created, kind: 'login' }, unread_count: 1 },
}
const file: Message = {
  chat_id: 'a', message_id: 'a9', kind: 'file', sender_id: 'other', created_seq: '9', updated_seq: '9',
  created_at: created, text: '', can_edit: false, can_delete: true, content_version: 1,
  attachment: { asset_id: 'asset', name: 'План.pdf', has_preview: true, mime: 'application/pdf', size: 1024,
    duration: null, height: null, width: null },
}
const history: History = { items: [file], has_more: true, snapshot_seq: '9', membership_id: direct.membership_id }

test('local search stays inside visible titles and usernames, includes archive and never lists Security', () => {
  assert.deepEqual(savedChats(list, false, ''), [direct])
  assert.deepEqual(savedChats(list, true, ''), [archived])
  assert.deepEqual(savedChats(list, true, '@petya'), [])
  assert.deepEqual(savedChats(list, false, '  ПЕТР '), [direct])
  assert.deepEqual(savedChats(list, false, '@pe'), [direct])
  assert.deepEqual(savedChats(list, false, 'театр'), [archived])
  assert.deepEqual(savedChats(list, false, 'тр'), [direct, archived])
  assert.deepEqual(savedChats(list, false, 'субботу'), [])
  assert.deepEqual(savedChats(list, false, 'security'), [])
})

test('a late read never crosses membership or chat boundaries, including hidden and rejoined rows', () => {
  assert.equal(savedSelection(list, undefined, history), undefined)
  assert.equal(savedSelection(list, hidden, { ...history, membership_id: hidden.membership_id }), undefined)
  assert.equal(savedSelection(list, { ...direct, membership_id: 'old' }, history), undefined)
  assert.equal(savedSelection(list, archived, history)?.history, undefined)
  assert.equal(savedSelection(list, direct, { ...history, items: [{ ...file, chat_id: 'other' }] })?.history, undefined)
  assert.deepEqual(savedSelection(list, { ...direct, title: 'Старое имя' }, history), { chat: direct, history })
})

test('uncached files show metadata and a connection hint, deleted media exposes nothing', () => {
  assert.deepEqual(savedAttachment(file), { title: 'Файл · План.pdf', note: '1 КиБ · ' + local.missing })
  assert.equal(savedAttachment({ ...file, deleted_at: created }), undefined)
  assert.equal(savedAttachment({ ...file, kind: 'text', attachment: null }), undefined)
  assert.deepEqual(savedAttachment({ ...file, kind: 'sticker', attachment: null, sticker_id: 'secret' }),
    { title: 'Стикер', note: local.missing })
})

const photo: Message = { ...file, kind: 'photo', attachment: { ...file.attachment!,
  name: 'Фотография.png', mime: 'image/png' } }
const key = { kind: 'photo', chatId: 'a', membershipId: 'a1', messageId: 'a9', assetId: 'asset' } as const
const owner = { origin: 'https://example.test', accountId: 'a', sessionId: 's' }
const image: ImageBytes = { mime: 'image/png', data: new ArrayBuffer(16) }

test('avatar and preview keys bind the current file, chat and membership. Videos and documents never get full-image keys', () => {
  assert.equal(avatarKey(direct), undefined)
  assert.deepEqual(avatarKey({ ...direct, avatar_id: 'pic' }),
    { kind: 'avatar', chatId: 'a', membershipId: 'a1', avatarId: 'pic' })
  assert.deepEqual(avatarKey(undefined, 'profile'),
    { kind: 'avatar', chatId: '', membershipId: '', avatarId: 'profile' })
  assert.deepEqual(attachmentKey(photo, direct, 'photo'), key)
  assert.deepEqual(attachmentKey(photo, direct, 'preview'), { ...key, kind: 'preview' })
  assert.deepEqual(attachmentKey({ ...photo, kind: 'video' }, direct, 'preview'), { ...key, kind: 'preview' })
  assert.equal(attachmentKey({ ...photo, kind: 'video' }, direct, 'photo'), undefined)
  assert.equal(attachmentKey({ ...photo, deleted_at: created }, direct, 'photo'), undefined)
  assert.equal(attachmentKey({ ...photo, attachment: { ...photo.attachment!, has_preview: false } }, direct, 'preview'), undefined)
  assert.equal(attachmentKey(photo, archived, 'photo'), undefined)
  assert.equal(attachmentKey(file, direct, 'preview'), undefined)
  assert.equal(attachmentKey(file, direct, 'photo'), undefined)
})

test('a saved photo closes on cache invalidation, deletion, asset change or lost participation', () => {
  const page = { ...history, items: [photo] }
  const target = { messageId: 'a9', membershipId: 'a1', assetId: 'asset', revision: 1 }
  assert.deepEqual(savedPhoto(direct, page, target, 1), photo)
  assert.deepEqual(savedAttachment(photo, true), { title: 'Фото · Фотография.png', note: '1 КиБ' })
  assert.equal(savedPhoto(direct, page, target, 2), undefined)
  assert.equal(savedPhoto(hidden, page, target, 1), undefined)
  assert.equal(savedPhoto({ ...direct, membership_id: 'new' }, page, target, 1), undefined)
  assert.equal(savedPhoto(direct, { ...page, membership_id: 'new' }, target, 1), undefined)
  assert.equal(savedPhoto(direct, { ...page, items: [{ ...photo, deleted_at: created }] }, target, 1), undefined)
  assert.equal(savedPhoto(direct, page, { ...target, assetId: 'changed' }, 1), undefined)
  assert.equal(savedPhoto(direct, history, target, 1), undefined)
})

test('read-only image requests never admit a fetch even with a restored session, including cache misses', async () => {
  const signal = new AbortController().signal
  const access = { owner, readOnly: true }
  const network = { sessionId: 's', fetch: async () => assert.fail('offline network request') }
  const cache: Parameters<typeof resolveImage>[0] = {
    async load(actual, requested, cancellation, fetch) {
      assert.deepEqual(actual, owner)
      assert.equal(cancellation, signal)
      assert.equal(fetch, undefined)
      return requested.kind === 'sticker' ? undefined : image
    },
  }
  assert.equal(await resolveImage(cache, access, key, signal, network), image)
  assert.equal(await resolveImage(cache, access, { kind: 'sticker', stickerId: 'id' }, signal, network), undefined)
  assert.equal(await resolveImage(cache, access, undefined, signal, network), undefined)
  assert.equal(await resolveImage(cache, { owner, readOnly: false }, key, signal), image)
  assert.equal(await resolveImage(cache, undefined, key, signal), undefined)
})

test('live requests use the cache-owned signal. Browser requests bypass storage. A stale session cannot fetch.', async () => {
  const request = new AbortController()
  const shared = new AbortController()
  const access = { owner, readOnly: false }
  const calls: AbortSignal[] = []
  const network = { sessionId: 's', fetch: async (signal: AbortSignal) => { calls.push(signal); return image } }
  const cache: Parameters<typeof resolveImage>[0] = {
    async load(_owner, requested, _signal, fetch) {
      assert.deepEqual(requested, key)
      return fetch?.(shared.signal)
    },
  }
  assert.equal(await resolveImage(cache, access, key, request.signal, network), image)
  assert.equal(await resolveImage(cache, undefined, key, request.signal, network), image)
  assert.equal(await resolveImage(cache, access, key, request.signal, { ...network, sessionId: 'old' }), undefined)
  request.abort()
  assert.equal(await resolveImage(cache, access, key, request.signal, network), undefined)
  assert.deepEqual(calls, [shared.signal, request.signal])
})
