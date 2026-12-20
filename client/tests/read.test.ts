import assert from 'node:assert/strict';
import test from 'node:test';
import type { Chat } from '../src/api/chat';
import { applyRead, mergeChatList, ReadPositions } from '../src/sync/read.ts';

const chat: Chat = {
  kind: 'direct', chat_id: 'chat', membership_id: 'member',
  title: 'Борис', description: null, role: 'member', members_count: 2,
  blocked: false, blocked_by_me: false, archived: false, hidden: false, pinned_at: null, muted: false,
  peer: { account_id: 'peer', username: 'boris', display_name: 'Борис' },
  created_at: '2026-12-13T10:00:00Z', last_message: null,
  last_event_seq: '9007199254740994', last_read_seq: '9007199254740992', unread_count: 2,
};
const newer = { ...chat, last_read_seq: '9007199254740993', unread_count: 1 };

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
