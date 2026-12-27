import assert from 'node:assert/strict'
import test from 'node:test'
import type { Chat } from '../src/api/chat'
import { canPin, chatForActions, chatShortcuts, conversationPath, pinSwipe,
  previewFor, searchChats, searchTabResults, unreadBadge, withSecurity } from '../src/features/conversationList.ts'

const row: Chat = {
  kind: 'group', chat_id: 'a', membership_id: 'a-1', title: 'Клуб', peer: null, role: 'member',
  description: null, members_count: 7, created_at: '2026-12-01T08:13:59Z',
  hidden: false, archived: false, pinned_at: null, muted: false, blocked: false, blocked_by_me: false,
  last_message: null, last_event_seq: '1', last_read_seq: '0', unread_count: 0,
}

test('only a substantial left swipe commits a pin, a short or reversed swipe springs back', () => {
  assert.equal(pinSwipe(-5, 6), 'pending')
  assert.equal(pinSwipe(-16, 5), 'drag')
  assert.equal(pinSwipe(-75, 4), 'drag')
  assert.equal(pinSwipe(-76, -6), 'commit')
  assert.equal(pinSwipe(-150, 15), 'commit')
  assert.equal(pinSwipe(-30, 2), 'drag')
  assert.equal(pinSwipe(80, 0), 'cancel')
  assert.equal(pinSwipe(-9, 70), 'cancel')
  assert.equal(pinSwipe(-100, -90), 'cancel')
})

test('only visible ordinary chats in the main list allow pinning or unpinning', () => {
  assert.equal(canPin(row), true)
  assert.equal(canPin({ ...row, kind: 'direct', pinned_at: row.created_at }), true)
  assert.equal(canPin({ ...row, archived: true }), false)
  assert.equal(canPin({ ...row, hidden: true }), false)
  assert.equal(canPin({ kind: 'system' }), false)
})

test('a row menu follows the live membership and never falls back to another open or rejoined chat', () => {
  const active = { ...row, chat_id: 'b', membership_id: 'b-1' }
  const archived = { ...row, archived: true }
  assert.equal(chatForActions([active, archived], row.membership_id), archived)
  assert.equal(chatForActions([active], row.membership_id), undefined)
  assert.equal(chatForActions([{ ...row, membership_id: 'a-2' }], row.membership_id), undefined)
  assert.equal(chatForActions([{ ...row, hidden: true }], row.membership_id), undefined)
})

test('menu, accessibility actions and details reflect the current preferences', () => {
  const actions = (chat: Chat) => chatShortcuts(chat).map(({ name, label, fields }) => [name, label, fields])
  assert.deepEqual(actions({ ...row, kind: 'saved' }), [
    ['pin', 'Закрепить', { pinned: true }],
    ['archive', 'В архив', { archived: true }],
  ])
  assert.deepEqual(actions({ ...row, kind: 'saved', archived: true }), [
    ['archive', 'Вернуть из архива', { archived: false }],
  ])
  assert.deepEqual(actions(row), [
    ['pin', 'Закрепить', { pinned: true }],
    ['mute', 'Отключить уведомления', { muted: true }],
    ['archive', 'В архив', { archived: true }],
  ])
  assert.deepEqual(actions({ ...row, pinned_at: row.created_at })[0], ['pin', 'Открепить', { pinned: false }])
  assert.deepEqual(actions({ ...row, archived: true, muted: true }), [
    ['mute', 'Включить уведомления', { muted: false }],
    ['archive', 'Вернуть из архива', { archived: false }],
  ])
  assert.deepEqual(actions({ ...row, hidden: true }), [])
})

const peer = { account_id: 'p', display_name: 'Пётр', username: 'petya' }
const last = { author: peer, sender_id: peer.account_id, message_id: 'm', created_seq: '1',
  created_at: row.created_at, text: '  Привет!\nКак\tдела?  ' }

test('preview distinguishes group and own messages, omits deleted content and leaves the message intact', () => {
  const group = { ...row, last_message: last }
  const direct: Chat = { ...group, kind: 'direct', peer }
  assert.deepEqual(previewFor(group, 'me'), { author: 'Пётр', text: 'Привет! Как дела?' })
  assert.deepEqual(previewFor(direct, 'me'), { author: undefined, text: 'Привет! Как дела?' })
  assert.deepEqual(previewFor(direct, 'p'), { author: 'Вы', text: 'Привет! Как дела?' })
  assert.deepEqual(previewFor({ ...group, last_message: { ...last, author: null, text: 'Фото' } }, 'me'),
    { author: 'Участник', text: 'Фото' })
  assert.deepEqual(previewFor({ ...group, last_message: { ...last, deleted_at: last.created_at } }, 'p'),
    { text: 'Сообщение удалено' })
  assert.deepEqual(previewFor(row, 'me'), { text: 'Пока нет сообщений' })
  assert.equal(last.text, '  Привет!\nКак\tдела?  ')
})

test('search stays in the visible list, keeps the sort order and never searches message bodies', () => {
  const direct: Chat = { ...row, chat_id: 'b', membership_id: 'b-1', kind: 'direct', peer,
    title: peer.display_name, last_message: last, pinned_at: row.created_at }
  const archive = { ...row, chat_id: 'c', membership_id: 'c-1', archived: true }
  const all = [direct, row, archive, { ...row, hidden: true }]
  const list = withSecurity(all, row.created_at)
  assert.equal(searchChats(list, '  '), list)
  assert.deepEqual(list.map(conversationPath), ['/chats/b', '/chats/security', '/chats/a'])
  for (const q of ['  ПЕтр ', 'Пётр', '@PeT', 'petya']) assert.deepEqual(searchChats(list, q), [direct])
  assert.deepEqual(searchChats(list, 'security'), [{ kind: 'system' }])
  assert.deepEqual(searchChats(list, 'клуб'), [row])
  assert.deepEqual(searchChats(list, 'Привет'), [])
  assert.deepEqual(searchChats(withSecurity(all, row.created_at, true), 'КЛУБ'), [archive])
})

test('phone search includes matching archived conversations only for non-empty queries', () => {
  const archived: Chat = { ...row, chat_id: 'b', membership_id: 'b-1', archived: true, kind: 'direct',
    title: 'Пётр из клуба', peer, last_message: last }
  const chats = [archived, row, { ...row, hidden: true }, { ...archived, hidden: true }]
  const find = (query: string) => searchTabResults(chats, row.created_at, query).map(conversationPath)
  assert.deepEqual(find('   '), ['/chats/security', '/chats/a'])
  assert.deepEqual(find('КЛУБ'), ['/chats/a', '/chats/b'])
  assert.deepEqual(find('@petya'), ['/chats/b'])
  assert.deepEqual(find('Security'), ['/chats/security'])
  assert.deepEqual(find('Привет'), [])
  assert.equal(chats.length, 4)
})

test('chats tab sums all visible unread counts, including archive and security, and removes an empty badge', () => {
  const messages = [{ ...row, unread_count: 2, muted: true }, { ...row, archived: true, unread_count: 3 },
    { ...row, hidden: true, unread_count: 10 }]
  assert.equal(unreadBadge(messages, 1), '6')
  assert.equal(unreadBadge([row]), undefined)
  assert.equal(unreadBadge([], 99), '99')
  assert.equal(unreadBadge(messages, 95), '99+')
})
