import assert from 'node:assert/strict'
import test from 'node:test'
import { canOpenPush, decodePush } from '../src/sync/push.ts'

const chat_id = 'df7152ee-6dc5-4ed1-bf65-13e89749d44d'
const membership_id = '845e3ce0-cf5f-45bc-9d65-bd7d380dd00b'
const payload = { kind: 'message', chat_id, membership_id }

test('push hints ignore links and commands and require a well-formed destination', () => {
  assert.deepEqual(decodePush({ kind: 'security', event_id: 7, action: 'approve', url: '/private' }),
    { kind: 'security', eventId: 7 })
  for (const invalid of [null, {}, { kind: 'security' }, { kind: 'security', event_id: -1 },
    { kind: 'security', event_id: 0.1 }, { kind: 'security', event_id: Number.MAX_SAFE_INTEGER + 1 },
    { kind: 'message', chat_id }, { ...payload, membership_id: '' }, { ...payload, chat_id: '../security' },
    { ...payload, kind: 'approval' }]) {
    assert.equal(decodePush(invalid), null)
  }
})

test('a stale push cannot open a muted, hidden, blocked, left or rejoined conversation', () => {
  const hint = decodePush(payload)
  assert.ok(hint && hint.kind === 'message')
  const fresh = { chat_id, membership_id, hidden: false, muted: false, blocked: false }
  assert.equal(canOpenPush(hint, [fresh]), true)
  assert.equal(canOpenPush(hint, []), false)
  for (const change of [{ hidden: true }, { muted: true }, { blocked: true },
    { chat_id: membership_id }, { membership_id: chat_id }]) {
    assert.equal(canOpenPush(hint, [{ ...fresh, ...change }]), false)
  }
})
