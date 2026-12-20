import assert from 'node:assert/strict';
import test from 'node:test';
import type { Chat } from '../src/api/chat';
import { applyRead, mergeChatList, outgoingStatus, ReadPositions } from '../src/sync/read.ts';

const chat: Chat = {
  kind: 'direct', chat_id: 'chat', membership_id: 'member',
  title: 'Борис', description: null, role: 'member', members_count: 2,
  blocked: false, blocked_by_me: false, archived: false, hidden: false, pinned_at: null, muted: false,
  peer: { account_id: 'peer', username: 'boris', display_name: 'Борис' },
  created_at: '2026-12-13T10:00:00Z', last_message: null,
  last_event_seq: '9007199254740994', last_read_seq: '9007199254740992', unread_count: 2,
};
const newer = { ...chat, last_read_seq: '9007199254740993', unread_count: 1 };

test('only a receipt for an outgoing, undeleted message changes the sent mark', () => {
  const outgoing = { sender_id: 'me', created_seq: chat.last_read_seq };
  assert.equal(outgoingStatus(chat, null, 'me'), undefined);
  assert.equal(outgoingStatus(newer, outgoing, 'me'), 'sent');
  const received = { ...newer, read_receipts: [{ after_seq: '0', through_seq: outgoing.created_seq }] };
  assert.equal(outgoingStatus(received, outgoing, 'me'), 'read');
  assert.equal(outgoingStatus(received, outgoing, 'peer'), undefined);
  assert.equal(outgoingStatus(received, { ...outgoing, deleted_at: chat.created_at }, 'me'), undefined);
  assert.equal(outgoingStatus(received, { ...outgoing, created_seq: newer.last_read_seq }, 'me'), 'sent');
});

test('group receipts preserve gaps, exclusive starts and inclusive ends beyond Number precision', () => {
  const group: Chat = {
    ...chat, kind: 'group', peer: null, last_read_seq: chat.last_event_seq, read_receipts: [
      { after_seq: '0', through_seq: '5' },
      { after_seq: chat.last_read_seq, through_seq: newer.last_read_seq },
    ],
  };
  const mark = (created_seq: string) => outgoingStatus(group, { sender_id: 'me', created_seq }, 'me');
  assert.equal(mark('5'), 'readInGroup');
  assert.equal(mark('6'), 'sent');
  assert.equal(mark(chat.last_read_seq), 'sent');
  assert.equal(mark(newer.last_read_seq), 'readInGroup');
  assert.equal(mark(chat.last_event_seq), 'sent');
});

test('a concurrent badge update keeps receipts from the list even without chat events', () => {
  const withReceipt = { ...chat, read_receipts: [{ after_seq: '0', through_seq: chat.last_event_seq }] };
  const expected = { ...newer, read_receipts: withReceipt.read_receipts };
  assert.deepEqual(mergeChatList([newer], [withReceipt], [chat]), [expected]);
  assert.deepEqual(applyRead(withReceipt, newer), expected);
  const replaced = { ...chat, membership_id: 'next' };
  assert.deepEqual(mergeChatList([expected], [replaced]), [replaced]);
});

test('a sparse history matches only the covered outgoing sequences', () => {
  const read_receipts = Array.from({ length: 1001 }, (_, i) =>
    ({ after_seq: String(i * 3), through_seq: String(i * 3 + 2) }));
  const history = { ...chat, read_receipts };
  for (let seq = 1; seq <= 3003; seq++) {
    const status = outgoingStatus(history, { sender_id: 'me', created_seq: String(seq) }, 'me');
    assert.equal(status, seq % 3 === 0 ? 'sent' : 'read');
  }
});

test('only the highest position is sent after the previous PUT completes', () => {
  const reads = new ReadPositions();
  assert.equal(reads.observe(chat, chat.last_read_seq), false);
  assert.equal(reads.observe(chat, newer.last_read_seq), true);
  assert.equal(reads.take(chat), newer.last_read_seq);
  assert.equal(reads.observe(chat, chat.last_event_seq), true);
  assert.equal(reads.observe(chat, newer.last_read_seq), false);
  assert.equal(reads.take(chat), undefined);
  reads.finish(chat.membership_id, newer.last_read_seq);
  assert.equal(reads.take(newer), chat.last_event_seq);
  reads.finish(chat.membership_id, chat.last_event_seq);
  assert.equal(reads.take(newer), undefined);
});

test('retry an unconfirmed read after sync unless another tab already advanced it', () => {
  const reads = new ReadPositions();
  reads.observe(chat, newer.last_read_seq);
  assert.equal(reads.take(chat), newer.last_read_seq);
  reads.finish(chat.membership_id);
  assert.equal(reads.take(chat), newer.last_read_seq);
  reads.finish(chat.membership_id);
  assert.equal(reads.take(newer), undefined);
  assert.equal(reads.take(chat), undefined);
});

test('membership loss and logout drop unsent reads', () => {
  const reads = new ReadPositions();
  reads.observe(chat, newer.last_read_seq);
  reads.forget(chat.membership_id);
  assert.equal(reads.take(chat), undefined);
  reads.observe(chat, newer.last_read_seq);
  reads.clear();
  assert.equal(reads.take(chat), undefined);
});

test('a late GET cannot restore a badge after a PUT and a late PUT cannot hide newer arrivals', () => {
  assert.deepEqual(applyRead(chat, newer), newer);
  assert.deepEqual(mergeChatList([newer], [chat]), [newer]);
  assert.equal(applyRead(newer, chat), newer);
  const arrival = { ...newer, last_event_seq: '9007199254740995', unread_count: 2 };
  assert.equal(applyRead(arrival, { ...chat, last_read_seq: chat.last_event_seq, unread_count: 0 }), arrival);
  assert.deepEqual(mergeChatList([arrival], [newer]), [arrival]);
  assert.deepEqual(mergeChatList([arrival], [newer], [newer]), [arrival]);
  assert.deepEqual(mergeChatList([arrival], [newer], [arrival]), [newer]);
  assert.deepEqual(mergeChatList([newer], [arrival]), [arrival]);
});

test('only the current membership can update its counter, even in the same chat', () => {
  const next = { ...chat, membership_id: 'different' };
  assert.deepEqual(mergeChatList([newer], [next]), [next]);
  assert.equal(applyRead(next, newer), next);
  assert.deepEqual(mergeChatList([newer], []), []);
});
