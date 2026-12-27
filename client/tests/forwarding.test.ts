import assert from 'node:assert/strict'
import { test } from 'node:test'
import { Outbox, sendBody } from '../src/sync/outbox.ts'
import { messageRights } from '../src/features/groups/permissions.ts'

const owner = { sessionId: 'session', accountId: 'sender' }
const target = { chatId: 'b', membershipId: 'new' }
const forward = { source_chat_id: 'a', source_membership_id: 'old', source_message_id: 'original', source_content_version: 3 }
const send = { ...target, text: '', id: 'key', forward }
const access = { ...owner, ...target, canSend: true }

test('a forward serializes just the selected version and survives a preparation pause and ambiguous delivery', () => {
  const box = new Outbox(owner)
  for (const extra of [{ text: 'fake' }, { replyToId: 'quote' }, { chatId: 'a' }]) {
    assert.equal(box.enqueue({ ...send, ...extra }, true), null)
  }
  const item = box.enqueue(send, true)!
  const expected = { kind: 'forward', client_message_id: 'key', ...forward }
  assert.deepEqual(sendBody(item), expected)
  box.pausePreparation(item.id)
  assert.deepEqual(box.reconcile(access, []), [])
  assert.deepEqual(sendBody(box.retry(item.id)!), expected)
  box.failed(item.id, true)
  const [retry] = box.reconcile(access, [])
  assert.deepEqual(sendBody(retry), expected)
  box.failed(item.id, true)
  assert.deepEqual(box.reconcile(access, []), [])
  assert.equal(box.list()[0].status, 'failed')
  box.reconcile(access, [{ chat_id: 'b', client_message_id: 'key', sender_id: 'sender' }])
  assert.equal(box.list().length, 0)
})

test('rejoining either chat discards a pending forward', () => {
  for (const [source, dest] of [['old', 'rejoined'], ['rejoined', 'new']]) {
    const box = new Outbox(owner)
    box.enqueue(send, true)
    box.retain(owner, [{ chat_id: 'a', membership_id: source }, { chat_id: 'b', membership_id: dest }])
    assert.equal(box.list().length, 0)
  }
})

test('forwarded text retains copy, reaction and delete but cannot be edited by its sender', () => {
  const rights = messageRights({ kind: 'text', text: 'hi', forwarded_from: { author_display_name: 'Лена' } },
    true, false, false)
  assert.deepEqual(rights, { edit: false, copy: true, react: true, remove: true })
})
