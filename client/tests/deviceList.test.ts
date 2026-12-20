import assert from 'node:assert/strict'
import test from 'node:test'
import type { Chat } from '../src/api/chat'
import { withSecurity } from '../src/features/conversationList.ts'
import { nextRestrictionCheck, restrictionDelay } from '../src/features/devices/restrictions.ts'

test('permission countdown uses the server clock across timezone changes and the exact boundary', () => {
  const until = '2026-12-21T15:00:00+03:00'
  assert.equal(restrictionDelay(until, '2026-12-20T12:00:00Z'), 86_400_000)
  assert.equal(restrictionDelay(until, '2026-12-21T11:59:59.999Z'), 1)
  assert.equal(restrictionDelay(until, '2026-12-21T12:00:00Z'), 0)
  assert.equal(restrictionDelay(until, '2026-12-21T12:00:01Z'), 0)
  assert.equal(restrictionDelay(null, '2026-12-20T12:00:00Z'), 0)
})

test('device list rechecks the first upcoming restriction, skipping elapsed restrictions', () => {
  const times = [null, '2026-12-21T12:02:00Z', '2026-12-21T12:01:00Z']
  assert.equal(nextRestrictionCheck(times, '2026-12-21T12:00:00Z'), 60_000)
  assert.equal(nextRestrictionCheck(times, '2026-12-21T12:01:30Z'), 30_000)
  assert.equal(nextRestrictionCheck(times, '2026-12-21T12:02:00Z'), undefined)
})

const empty: Chat = {
  kind: 'direct', chat_id: 'a', membership_id: 'one',
  title: 'SimpleChat Security', description: null, role: 'member', members_count: 2,
  archived: false, blocked: false, blocked_by_me: false, hidden: false, muted: false, pinned_at: null,
  peer: { account_id: 'peer', username: 'ordinary', display_name: 'SimpleChat Security' },
  created_at: '2026-12-20T11:30:00Z', last_message: null,
  last_event_seq: '0', last_read_seq: '0', unread_count: 0,
}
const active: Chat = {
  ...empty, chat_id: 'b', membership_id: 'two', created_at: '2026-12-20T09:30:00Z',
  last_event_seq: '1', last_message: {
    message_id: 'id', sender_id: 'peer', text: 'Hello', created_at: '2026-12-20T12:00:00Z', created_seq: '1',
  },
}

test('only an important event creates a system row, independently from user display names', () => {
  const chats = [active, empty]
  assert.equal(withSecurity(chats), chats)
  assert.deepEqual(withSecurity([], '2026-12-20T10:00:00Z'), [{ kind: 'system' }])
  assert.deepEqual(withSecurity(chats, '2026-12-20T11:45:00Z'), [active, { kind: 'system' }, empty])
  assert.deepEqual(withSecurity(chats, '2026-12-20T12:00:00Z'), [{ kind: 'system' }, active, empty])
  assert.deepEqual(withSecurity(chats, '2026-12-20T11:00:00Z'), [active, empty, { kind: 'system' }])
  assert.deepEqual(chats, [active, empty])
})
