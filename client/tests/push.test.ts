import assert from 'node:assert/strict'
import test from 'node:test'
import { canOpenPush, decodePush, pushPermissionCheck, type PushPermission } from '../src/sync/push.ts'

test('notification permission waits for active chats and prompts automatically once', async () => {
  let active = false
  let requests = 0
  const check = pushPermissionCheck(async () => 'ask', async () => {
    requests++
    return requests === 1 ? 'ask' : 'allowed'
  }, () => active)
  assert.equal(await check(), 'ask')
  assert.equal(requests, 0)
  active = true
  assert.equal(await check(), 'ask')
  assert.equal(await check(), 'ask')
  assert.equal(requests, 1)
  assert.equal(await check(true), 'allowed')
  assert.equal(requests, 2)
})

test('denial and subsequent changes in iOS Settings never trigger another prompt', async () => {
  let state: PushPermission = 'ask'
  let requests = 0
  const check = pushPermissionCheck(async () => state, async () => {
    requests++
    state = 'blocked'
    return state
  }, () => true)
  assert.equal(await check(), 'blocked')
  assert.equal(await check(true), 'blocked')
  state = 'allowed'
  assert.equal(await check(), 'allowed')
  assert.equal(requests, 1)
  const restored = pushPermissionCheck(async () => state, async () => assert.fail('already granted'), () => true)
  assert.equal(await restored(), 'allowed')
})

const chat_id = 'df7152ee-6dc5-4ed1-bf65-13e89749d44d'
const membership_id = '845e3ce0-cf5f-45bc-9d65-bd7d380dd00b'
const payload = { kind: 'message', chat_id, membership_id }

test('push hints ignore links and commands and require a well-formed destination', () => {
  assert.deepEqual(decodePush({ kind: 'security', event_id: 7, action: 'approve', url: '/private' }),
    { kind: 'security', eventId: 7 })
  for (const invalid of [null, {}, { kind: 'security' }, { kind: 'security', event_id: -1 },
    { kind: 'security', event_id: 0.1 }, { kind: 'security', event_id: Number.MAX_SAFE_INTEGER + 1 },
    { kind: 'message', chat_id }, { ...payload, membership_id: '' }, { ...payload, chat_id: '../security' },
    { kind: 'membership', chat_id }, { kind: 'membership', membership_id, chat_id: '../security' },
    { ...payload, kind: 'approval' }]) {
    assert.equal(decodePush(invalid), null)
  }
})

test('only message hints can open a direct chat and both kinds require current group access', () => {
  const group = { kind: 'group', chat_id, membership_id, hidden: false, muted: false, blocked: false } as const
  for (const kind of ['message', 'membership'] as const) {
    const hint = decodePush({ ...payload, kind, url: '/private', action: 'invite', preview: { title: 'Ignore' } })
    assert.ok(hint && hint.kind === kind)
    assert.deepEqual(hint, { kind, chatId: chat_id, membershipId: membership_id })
    assert.equal(canOpenPush(hint, [group]), true)
    assert.equal(canOpenPush(hint, [{ ...group, kind: 'direct' }]), kind === 'message')
    assert.equal(canOpenPush(hint, [{ ...group, kind: 'saved' }]), false)
    assert.equal(canOpenPush(hint, []), false)
    for (const change of [{ hidden: true }, { muted: true }, { blocked: true },
      { chat_id: membership_id }, { membership_id: chat_id }]) {
      assert.equal(canOpenPush(hint, [{ ...group, ...change }]), false)
    }
  }
})
