import assert from 'node:assert/strict';
import { test } from 'node:test';
import { Outbox, mergeHistory } from '../src/sync/outbox.ts';

const session = { accountId: 'alice', sessionId: 'iphone' };
const chat = { chatId: 'direct', membershipId: 'member' };
const access = { ...session, ...chat, canSend: true };
const command = { ...chat, id: 'key', text: 'Привет!' };
const receipt = { chat_id: 'direct', sender_id: 'alice', client_message_id: 'key' };

test('a committed send with a lost response is confirmed from history without resubmitting', () => {
  const queue = new Outbox(session);
  queue.enqueue(command, true);
  queue.failed('key', true);
  assert.equal(queue.list()[0]?.status, 'uncertain');
  assert.deepEqual(queue.reconcile(access, [receipt, receipt]), []);
  assert.deepEqual(queue.list(), []);
  assert.equal(queue.retry('key'), null);
});

test('history can confirm a message before the pending request reports a timeout', () => {
  const queue = new Outbox(session);
  queue.enqueue(command, true);
  assert.deepEqual(queue.reconcile(access, [receipt]), []);
  queue.failed('key', true);
  assert.deepEqual(queue.reconcile(access, []), []);
  assert.deepEqual(queue.list(), []);
});

test('only one automatic retry, using the original request, after a fresh check', () => {
  const queue = new Outbox(session);
  const first = queue.enqueue(command, true);
  assert.deepEqual(queue.reconcile(access, []), []);
  queue.failed('key', true);
  assert.equal(queue.retry('key'), null);
  const unrelated = [
    { ...receipt, sender_id: 'bob' },
    { ...receipt, chat_id: 'other' },
    { ...receipt, client_message_id: null },
  ];
  assert.deepEqual(queue.reconcile(access, unrelated), [first]);
  assert.deepEqual(queue.reconcile(access, []), []);
  assert.equal(queue.retry('key'), null);
  queue.failed('key', true);
  assert.deepEqual(queue.reconcile(access, []), []);
  assert.equal(queue.list()[0]?.status, 'failed');
  assert.deepEqual(queue.retry('key'), first);
  assert.equal(queue.retry('key'), null);
  queue.remove('key');
  queue.failed('key', false);
  assert.deepEqual(queue.list(), []);
});

test('offline drafts and explicit rejections only retry on a manual action', () => {
  const queue = new Outbox(session);
  assert.equal(queue.enqueue(command, false)?.status, 'offline');
  assert.equal(queue.retry('key'), null);
  assert.deepEqual(queue.reconcile(access, []), []);
  assert.equal(queue.list()[0]?.status, 'offline');
  const first = queue.retry('key');
  assert.equal(first?.status, 'sending');
  queue.failed('key', true);
  assert.deepEqual(queue.reconcile(access, []), [first]);
  queue.failed('key', true);
  assert.deepEqual(queue.reconcile(access, []), []);
  queue.enqueue({ ...command, id: 'second' }, true);
  queue.failed('second', false);
  assert.deepEqual(queue.reconcile(access, []), []);
  assert.equal(queue.retry('second')?.status, 'sending');
});

test('denied access prevents all retries until explicitly retried after approval', () => {
  const queue = new Outbox(session);
  queue.enqueue(command, true);
  queue.failed('key', true);
  assert.deepEqual(queue.reconcile({ ...access, canSend: false }, []), []);
  assert.equal(queue.retry('key'), null);
  assert.deepEqual(queue.reconcile(access, []), []);
  assert.equal(queue.retry('key')?.status, 'sending');
});

test('reassignment or loss of membership discards only the affected commands', () => {
  const queue = new Outbox(session);
  queue.enqueue(command, true);
  queue.enqueue({ ...command, id: 'two', chatId: 'second' }, false);
  queue.enqueue({ ...command, id: 'three', chatId: 'third' }, false);
  queue.failed('key', true);
  assert.deepEqual(queue.reconcile({ ...access, membershipId: 'replacement' }, []), []);
  assert.deepEqual(queue.list('direct'), []);
  assert.equal(queue.list().length, 2);
  queue.retain(session, [{ chat_id: 'second', membership_id: 'member' }]);
  assert.deepEqual(queue.list().map(item => item.id), ['two']);
  queue.retain(session, [{ chat_id: 'second', membership_id: 'new' }]);
  assert.deepEqual(queue.list(), []);
});

test('account or session change clears all local commands', () => {
  const queue = new Outbox(session);
  queue.enqueue(command, true);
  queue.failed('key', true);
  assert.deepEqual(queue.reconcile({ ...access, accountId: 'bob' }, []), []);
  assert.deepEqual(queue.list(), []);
  queue.enqueue(command, false);
  queue.retain({ ...session, sessionId: 'web' }, [{ chat_id: 'direct', membership_id: 'member' }]);
  assert.deepEqual(queue.list(), []);
});

test('capacity applies across chats, duplicates cannot replace an existing command', () => {
  const queue = new Outbox(session);
  queue.enqueue(command, true);
  assert.equal(queue.enqueue({ ...command, text: 'different' }, true), null);
  for (let i = 1; i < 20; i++) {
    assert.ok(queue.enqueue({ ...command, id: String(i), chatId: 'second' }, false));
  }
  assert.equal(queue.enqueue({ ...command, id: 'overflow' }, true), null);
  assert.equal(queue.list('direct')[0]?.text, command.text);
  queue.remove('key');
  assert.ok(queue.enqueue({ ...command, id: 'overflow' }, true));
  queue.clear();
  assert.deepEqual(queue.list(), []);
});

test('the 15-minute boundary uses creation time, even after retry, and reports expiry once', () => {
  let now = 0;
  const queue = new Outbox(session, () => now);
  queue.enqueue(command, true);
  queue.failed('key', true);
  now = 15 * 60_000 - 1;
  assert.equal(queue.reconcile(access, []).length, 1);
  assert.equal(queue.expire(), 0);
  queue.enqueue({ ...command, id: 'new' }, false);
  now++;
  assert.deepEqual(queue.list().map(item => item.id), ['new']);
  assert.equal(queue.expire(), 1);
  assert.equal(queue.expire(), 0);
  now += 15 * 60_000;
  assert.deepEqual(queue.reconcile(access, []), []);
  assert.equal(queue.retry('new'), null);
  assert.equal(queue.expire(), 1);
});

test('command text keeps intentional spaces and counts Unicode code points after LF conversion', () => {
  const queue = new Outbox(session);
  for (const text of [' ', '\n', '\0', '🙂'.repeat(4097)]) {
    assert.equal(queue.enqueue({ ...command, text }, true), null);
  }
  const text = ' ' + '🙂'.repeat(4094) + '\r\n';
  assert.equal(queue.enqueue({ ...command, text }, true)?.text, ' ' + '🙂'.repeat(4094) + '\n');
});

test('merging old snapshots cannot resurrect deleted content or round 64-bit counters', () => {
  const old = {
    message_id: 'a', created_seq: '9007199254740992', updated_seq: '9007199254740992', text: 'old',
  };
  const next = {
    message_id: 'b', created_seq: '9007199254740993', updated_seq: '9007199254740993', text: 'new',
  };
  const deleted = { ...old, updated_seq: '9007199254740995', text: '' };
  const edited = { ...old, updated_seq: '9007199254740994', text: 'edit' };
  const older = { ...old, message_id: 'c', created_seq: '9', updated_seq: '9' };
  const later = { ...old, message_id: 'd', created_seq: '10', updated_seq: '10' };
  const previous = [next, old];
  const merged = mergeHistory(previous, [old, deleted, edited, later, older, next]);
  assert.deepEqual(merged, [older, later, deleted, next]);
  assert.deepEqual(mergeHistory(merged, [old, edited]), merged);
  assert.deepEqual(previous, [next, old]);
});
