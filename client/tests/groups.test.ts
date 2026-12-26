import assert from 'node:assert/strict'
import test from 'node:test'
import type { Chat } from '../src/api/chat'
import { withSecurity } from '../src/features/conversationList.ts'
import { canModerate, currentRole, messageRights, permissions } from '../src/features/groups/permissions.ts'
import { groups } from '../src/features/groups/strings.ts'

function row(id: string, day: number): Chat {
  return {
    kind: 'group', chat_id: id, membership_id: id + '-member', title: id, peer: null, role: 'member',
    description: null, members_count: 7, created_at: `2026-12-0${day}T08:13:59Z`,
    hidden: false, archived: false, pinned_at: null, muted: false, blocked: false, blocked_by_me: false,
    last_message: null, last_event_seq: '1', last_read_seq: '0', unread_count: 0,
  }
}

test('pinned rows stay ahead of the system chat while archive and hidden retain independent states', () => {
  const pinned = { ...row('pinned', 1), pinned_at: '2026-12-05T08:00:00Z' }
  const hidden = { ...row('hidden', 7), kind: 'direct' as const, hidden: true }
  const archived = { ...row('archived', 6), archived: true, unread_count: 1 }
  const recent = { ...row('recent', 5), muted: true, unread_count: 3 }
  const old = row('old', 2)
  const all = [pinned, hidden, archived, recent, old]
  const latest = '2026-12-04T11:00:00Z'
  assert.deepEqual(withSecurity(all, latest), [pinned, recent, { kind: 'system' }, old])
  assert.deepEqual(withSecurity(all, latest, true), [archived])
  assert.deepEqual(withSecurity(all), [pinned, recent, old])
  assert.equal(all.length, 5)
})

test('only the owner can change roles or remove an administrator, nobody can remove self or owner', () => {
  const member = { role: 'member' as const, account_id: 'a', username: 'name', display_name: 'Аня' }
  const admin = { ...member, role: 'admin' as const }
  for (const role of ['owner', 'admin', 'member'] as const) {
    assert.deepEqual(permissions(role, 'a', member), { remove: false, manage: false })
    assert.deepEqual(permissions(role, 'b', { ...member, role: 'owner' }), { remove: false, manage: false })
  }
  assert.deepEqual(permissions('owner', 'b', admin), { remove: true, manage: true })
  assert.deepEqual(permissions('admin', 'b', admin), { remove: false, manage: false })
  assert.deepEqual(permissions('admin', 'b', member), { remove: true, manage: false })
  assert.deepEqual(permissions('member', 'b', member), { remove: false, manage: false })
})

test('mismatched or missing membership data never grants a group command', () => {
  const self = { role: 'owner' as const, account_id: 'a', username: 'name', display_name: 'Аня' }
  assert.equal(currentRole('owner', 'a', [self]), 'owner')
  assert.equal(currentRole('owner', 'b', [self]), undefined)
  assert.equal(currentRole('owner', 'a'), undefined)
  assert.equal(currentRole('admin', 'a', [self]), undefined)
  assert.equal(currentRole('owner', 'a', [{ ...self, role: 'member' }]), undefined)
})

test('administrators may moderate members and past members but not other administrators or the owner', () => {
  const admin = { ...row('a', 1), role: 'admin' as const }
  const user = { account_id: 'b', username: 'name', display_name: 'Борис' }
  for (const role of ['owner', 'admin', 'member'] as const) {
    const roster = [{ ...user, role }]
    assert.equal(canModerate(admin, 'b', roster), role === 'member')
    assert.equal(canModerate({ ...admin, role: 'owner' }, 'b', roster), true)
    assert.equal(canModerate({ ...admin, role: 'member' }, 'b', roster), false)
  }
  assert.equal(canModerate(admin, 'b'), false)
  assert.equal(canModerate(admin, 'absent', []), true)
  assert.equal(canModerate({ ...admin, kind: 'direct' }, 'b', []), false)
})

test('message actions reflect authorship, blocks, deletion and sticker restrictions', () => {
  const row = { kind: 'photo' as const, text: '' }
  assert.deepEqual(messageRights(row, true, false, false), { copy: false, edit: true, remove: true, react: true })
  assert.deepEqual(messageRights(row, false, false, true), { copy: false, edit: false, remove: true, react: true })
  assert.deepEqual(messageRights(row, false, true, false), { copy: false, edit: false, remove: false, react: false })
  assert.deepEqual(messageRights(row, true, true, false), { copy: false, edit: false, remove: true, react: false })
  assert.equal(messageRights({ kind: 'sticker', text: '' }, true, false, false).edit, false)
  assert.equal(messageRights({ ...row, reactions: [{ emoji_id: 'heart', mine: true, count: 1 }] },
    false, true, false).react, true)
  assert.deepEqual(messageRights({ ...row, deleted_at: '2026-01-01' }, true, false, true),
    { copy: false, edit: false, remove: false, react: false })
})

test('a blocked incoming message keeps only Copy until deletion', () => {
  const row = { kind: 'text' as const, text: 'Привет' }
  assert.deepEqual(messageRights(row, false, true, false), { copy: true, edit: false, remove: false, react: false })
  assert.deepEqual(messageRights({ ...row, deleted_at: '2026-01-01' }, false, true, false),
    { copy: false, edit: false, remove: false, react: false })
})

test('participant counts use Russian plural forms including teens and hundreds', () => {
  assert.deepEqual([1, 2, 5, 11, 14, 21, 112, 122, 200].map(groups.people), [
    '1 участник', '2 участника', '5 участников', '11 участников', '14 участников',
    '21 участник', '112 участников', '122 участника', '200 участников',
  ])
})
