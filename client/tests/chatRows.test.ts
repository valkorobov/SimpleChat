import assert from 'node:assert/strict'
import test from 'node:test'
import type { Chat } from '../src/api/chat'
import { canPin, chatForActions, pinSwipe } from '../src/features/conversationList.ts'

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
