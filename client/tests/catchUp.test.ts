import assert from 'node:assert/strict';
import test from 'node:test';
import type { EventPage, History, Message } from '../src/api/chat';
import { ApiError } from '../src/api/transport/http.ts';
import { catchUp, prependHistory } from '../src/sync/catchUp.ts';

const chat = { chat_id: crypto.randomUUID(), membership_id: crypto.randomUUID() };
const sender = crypto.randomUUID();
const message = (seq: string): Message => ({
  message_id: crypto.randomUUID(), chat_id: chat.chat_id, sender_id: sender,
  created_seq: seq, updated_seq: seq, content_version: 1, kind: 'text', text: 'Привет',
  can_edit: true, can_delete: true,
  created_at: '2026-12-13T10:00:00Z',
});
const [one, two, three, four] = ['1', '2', '3', '4'].map(message);
const initial: History = {
  membership_id: chat.membership_id, items: [two], snapshot_seq: '2', has_more: true,
};

function delta(row: Message, last = row.created_seq): EventPage {
  return {
    membership_id: chat.membership_id, next_after: row.created_seq, last_event_seq: last,
    events: [{ kind: 'message.created', seq: row.created_seq, entity_id: row.message_id }],
    messages: [row], has_more: last !== row.created_seq,
  };
}

function unexpected(): never { throw new Error('Unexpected request'); }

test('a cold launch uses one snapshot, then a confirmed page survives losing the next response', async () => {
  let stored: History | undefined;
  const afters: string[] = [];
  const feed = { cached: () => stored, publish: (page: History) => { stored = page; } };
  stored = await catchUp(chat, { ...feed, events: unexpected, snapshot: async () => initial });
  await assert.rejects(catchUp(chat, {
    ...feed, snapshot: unexpected, events: async after => {
      afters.push(after);
      if (after === '2') return delta(three, '4');
      throw new ApiError(0, 'network_error');
    },
  }), { code: 'network_error' });
  assert.equal(stored.snapshot_seq, '3');
  const end = await catchUp(chat, {
    ...feed, snapshot: unexpected, events: async after => { afters.push(after); return delta(four); },
  });
  assert.deepEqual(afters, ['2', '3', '3']);
  assert.deepEqual(end, { ...initial, snapshot_seq: '4', items: [two, three, four] });
});

test('out-of-order receipt and previous history loaded during a delta are preserved', async () => {
  let stored = initial;
  const end = await catchUp(chat, {
    cached: () => stored, publish: page => { stored = page; }, snapshot: unexpected,
    events: async after => {
      if (after === '3') return delta(four);
      assert.equal(after, '2');
      stored = { ...initial, has_more: false, items: [one, two, four] };
      return delta(three, '4');
    },
  });
  assert.deepEqual(end, { ...initial, has_more: false, snapshot_seq: '4', items: [one, two, three, four] });
});

test('expired, unknown and discontinuous events replace all cached pages with one snapshot', async () => {
  const snapshot = { ...initial, items: [four], snapshot_seq: '4' };
  const unknown = delta(three);
  unknown.events[0].kind = 'future.change';
  for (const events of [
    async () => { throw new ApiError(410, 'cursor_expired'); },
    async () => unknown, async () => delta(four),
  ]) {
    let calls = 0;
    const updated = await catchUp(chat, {
      cached: () => initial, publish: unexpected, events,
      snapshot: async () => { calls++; return snapshot; },
    });
    assert.equal(calls, 1);
    assert.deepEqual(updated, snapshot);
  }
});

test('a concurrent receipt survives a reset but does not advance the applied cursor', async () => {
  let stored = initial;
  const receipt = { ...four, client_message_id: crypto.randomUUID() };
  const page = await catchUp(chat, {
    cached: () => stored, publish: unexpected,
    events: async () => { throw new ApiError(410, 'cursor_expired'); },
    snapshot: async () => {
      stored = { ...initial, items: [two, receipt] };
      return { ...initial, snapshot_seq: '3', items: [three] };
    },
  });
  assert.deepEqual(page, { ...initial, snapshot_seq: '3', items: [three, receipt] });
});

test('other membership or access failures do not import new history under an old key', async () => {
  const source = { cached: () => initial, publish: unexpected, snapshot: unexpected };
  const other = crypto.randomUUID();
  await assert.rejects(catchUp(chat, {
    ...source, events: async () => ({ ...delta(three), membership_id: other }),
  }), { code: 'stale_membership' });
  await assert.rejects(catchUp(chat, {
    ...source, events: async () => { throw new ApiError(404, 'chat_not_found'); },
  }), { status: 404 });
  await assert.rejects(catchUp(chat, {
    ...source, events: async () => delta(four), snapshot: async () => ({ ...initial, membership_id: other }),
  }), { code: 'stale_membership' });
});

test('a stale older page is read again and its own watermark never advances the feed', async () => {
  let calls = 0;
  const result = await prependHistory(chat, () => initial, async before => {
    assert.equal(before, two.created_seq);
    return { ...initial, snapshot_seq: ++calls === 1 ? '1' : '4', has_more: false, items: [one] };
  });
  assert.equal(calls, 2);
  assert.deepEqual(result, { ...initial, items: [one, two], has_more: false });
});

test('an older page arriving after a snapshot reset cannot reinsert old rows', async () => {
  let stored = initial;
  const result = await prependHistory(chat, () => stored, async () => {
    stored = { ...initial, items: [four], snapshot_seq: '4' };
    return { ...initial, items: [one], has_more: false };
  });
  assert.equal(result, undefined);
});
