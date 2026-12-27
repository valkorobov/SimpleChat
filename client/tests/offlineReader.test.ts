import assert from 'node:assert/strict'
import test from 'node:test'
import type { Chat, ChatList, History, Message } from '../src/api/chat'
import { local, savedAttachment, savedChats, savedSelection } from '../src/features/offline/content.ts'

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

test('cached attachments expose only metadata and a connection hint, deleted media exposes nothing', () => {
  assert.deepEqual(savedAttachment(file), { title: 'Файл · План.pdf', note: '1 КиБ · ' + local.missing })
  assert.equal(savedAttachment({ ...file, deleted_at: created }), undefined)
  assert.equal(savedAttachment({ ...file, kind: 'text', attachment: null }), undefined)
  assert.deepEqual(savedAttachment({ ...file, kind: 'sticker', attachment: null, sticker_id: 'secret' }),
    { title: 'Стикер', note: local.missing })
})
