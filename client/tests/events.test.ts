import assert from 'node:assert/strict';
import test from 'node:test';
import type { EventPage, History, Message } from '../src/api/chat';
import { applyEvents } from '../src/sync/events.ts';

const uuid = (n: number) => '7abc5dc6-c677-40b6-bf60-' + String(n).padStart(12, '0');
const chat = uuid(1);
const membership = uuid(2);
const makeMessage = (id: number, seq: string): Message => ({
  message_id: uuid(id), chat_id: chat, sender_id: uuid(3), created_seq: seq, updated_seq: seq,
  kind: 'text', text: 'Привет!', content_version: 1, created_at: '2026-12-13T10:00:00Z',
  can_edit: true, can_delete: true,
});
const first = makeMessage(10, '9007199254740992');
const second = makeMessage(11, '9007199254740993');
const third = makeMessage(12, '9007199254740994');
const history: History = {
  membership_id: membership, snapshot_seq: first.created_seq, items: [first], has_more: true,
};

function page(messages: Message[], last = messages.at(-1)?.created_seq ?? history.snapshot_seq): EventPage {
  const next = messages.at(-1)?.created_seq ?? history.snapshot_seq;
  return {
    membership_id: membership, next_after: next, last_event_seq: last, has_more: next !== last,
    events: messages.map(row => ({ kind: 'message.created', seq: row.created_seq, entity_id: row.message_id })),
    messages,
  };
}

test('only next_after advances the applied cursor, independently of message order and older history', () => {
  const before = { ...history, has_more: false };
  const partial = applyEvents(before, chat, page([second], third.created_seq));
  assert.deepEqual(partial, { ...before, items: [first, second], snapshot_seq: second.created_seq });
  assert.ok(partial);
  const complete = applyEvents(partial, chat, page([third]));
  const reversed = { ...page([second, third]), messages: [third, second] };
  assert.deepEqual(applyEvents(before, chat, reversed), complete);
  assert.deepEqual(complete, { ...before, items: [first, second, third], snapshot_seq: third.created_seq });
  assert.deepEqual(before.items, [first]);
  assert.deepEqual(reversed.messages, [third, second]);
});

test('a concurrent POST receipt or newer state cannot be duplicated or overwritten', () => {
  const receipt = { ...third, client_message_id: uuid(20) };
  const newer = { ...second, text: 'Изменено', content_version: 2, updated_seq: '9007199254740995' };
  const before = { ...history, items: [first, newer, receipt] };
  const applied = applyEvents(before, chat, page([second, receipt]));
  assert.deepEqual(applied, { ...before, snapshot_seq: third.created_seq });
  assert.ok(applied);
  assert.equal(applyEvents(applied, chat, page([second, receipt])), null);
  assert.equal(before.snapshot_seq, first.created_seq);
});

test('an entity may be newer than the page cursor but never newer than the server snapshot', () => {
  const updated = { ...second, text: 'Редакция', updated_seq: third.created_seq, content_version: 2 };
  const result = applyEvents(history, chat, page([updated], third.created_seq));
  assert.deepEqual(result, { ...history, items: [first, updated], snapshot_seq: second.created_seq });
  assert.equal(applyEvents(history, chat, page([updated])), null);
});

test('an empty page is valid only at the end of the journal', () => {
  assert.equal(applyEvents(history, chat, page([])), history);
  assert.equal(applyEvents(history, chat, page([], second.created_seq)), null);
  assert.equal(applyEvents(history, chat, { ...page([]), next_after: '0' }), null);
});

test('group changes advance the cursor without adding messages or masking a missing message', () => {
  const memberEvent = { kind: 'membership.changed', entity_id: membership, seq: second.created_seq };
  const metadata = { ...page([second]), events: [memberEvent], messages: [] };
  assert.deepEqual(applyEvents(history, chat, metadata), { ...history, snapshot_seq: second.created_seq });
  const mixed = page([second, third]);
  mixed.events[0] = { ...memberEvent, kind: 'chat.updated', entity_id: chat };
  assert.equal(applyEvents(history, chat, mixed), null);
  assert.equal(applyEvents(history, chat, { ...mixed, messages: [] }), null);
  assert.deepEqual(applyEvents(history, chat, { ...mixed, messages: [third] }), {
    ...history, snapshot_seq: third.created_seq, items: [first, third],
  });
});

test('pagination, access and sequence failures invalidate the whole page without mutating either input', () => {
  const valid = page([second, third]);
  const [a, b] = valid.events;
  const cases: unknown[] = [
    { membership_id: uuid(21) }, { has_more: true }, { has_more: 0 },
    { next_after: second.created_seq }, { last_event_seq: second.created_seq },
    { events: [b, a] }, { events: [a, a] }, { events: [a, null] },
    { events: [a, { ...b, kind: 'unknown' }] }, { events: [a, { ...b, seq: '9007199254740995' }] },
    { events: [a, { ...b, entity_id: a.entity_id }] },
    { events: [a, { ...b, entity_id: uuid(45) }] },
    { messages: [second] }, { messages: [second, third, first] },
    { messages: [second, second] }, { messages: [second, null] },
    { events: null }, { messages: {} },
  ];
  for (const patch of cases) {
    const invalid = Object.assign({}, valid, patch);
    const copy = structuredClone(invalid);
    assert.equal(applyEvents(history, chat, invalid), null, JSON.stringify(patch));
    assert.deepEqual(invalid, copy);
  }
  assert.equal(applyEvents(history, uuid(22), valid), null);
  assert.equal(applyEvents(history, chat, page([third])), null);
  assert.deepEqual(history.items, [first]);
  assert.equal(history.snapshot_seq, first.created_seq);
});

test('malformed messages and ambiguous receipts cannot be merged', () => {
  const valid = page([second]);
  for (const patch of [
    { chat_id: uuid(22) }, { created_seq: third.created_seq }, { updated_seq: first.created_seq },
    { sender_id: '' }, { client_message_id: 'broken' }, { text: '' }, { kind: 'image' },
    { content_version: 0 }, { content_version: 2 }, { created_at: 'invalid' }, { created_at: '2026' },
  ]) {
    const changed = { ...second, ...patch } as Message;
    assert.equal(applyEvents(history, chat, { ...valid, messages: [changed] }), null);
  }
  for (const conflict of [
    { ...second, message_id: uuid(48) }, { ...second, sender_id: uuid(49) },
    { ...second, created_seq: third.created_seq }, { ...first, chat_id: uuid(44) },
  ]) {
    assert.equal(applyEvents({ ...history, items: [conflict] }, chat, valid), null);
  }
  const command = uuid(42);
  const old = { ...first, client_message_id: command };
  const next = { ...second, client_message_id: command };
  const differentRequest = { ...next, client_message_id: uuid(41) };
  assert.equal(applyEvents({ ...history, items: [differentRequest] }, chat, page([next])), null);
  assert.equal(applyEvents({ ...history, items: [old] }, chat, page([next])), null);
  assert.ok(applyEvents({ ...history, items: [old] }, chat, page([{ ...next, sender_id: uuid(32) }])));
});

test('canonical signed-bigint bounds are enforced before cursor arithmetic', () => {
  const start = { ...history, snapshot_seq: '0', items: [] };
  const valid = page([makeMessage(42, '1')]);
  assert.ok(applyEvents(start, chat, valid));
  for (const bad of [0, 1, undefined, null, '', '+1', '-1', '00', '01', ' 1', '1e0', '9223372036854775808']) {
    const invalid = { ...valid, next_after: bad, last_event_seq: bad } as EventPage;
    assert.equal(applyEvents(start, chat, invalid), null);
    assert.equal(applyEvents({ ...start, snapshot_seq: bad as string }, chat, valid), null);
  }
  const end = { ...start, snapshot_seq: '9223372036854775806' };
  const atMax = page([makeMessage(42, '9223372036854775807')]);
  assert.ok(applyEvents(end, chat, atMax));
  assert.equal(applyEvents(end, chat, { ...atMax, last_event_seq: '9223372036854775808', has_more: true }), null);
});

test('a page may contain at most 200 events', () => {
  const start = { ...history, snapshot_seq: '0', items: [] };
  const messages = Array.from({ length: 201 }, (_, i) => makeMessage(100 + i, String(i + 1)));
  assert.equal(applyEvents(start, chat, page(messages)), null);
  assert.equal(applyEvents(start, chat, page(messages.slice(0, 200)))?.items.length, 200);
});

test('edits and reactions to one row share one state, a tombstone cannot be replaced by an old page', () => {
  const events = [
    { kind: 'message.edited', seq: second.created_seq, entity_id: first.message_id },
    { kind: 'reaction.changed', seq: third.created_seq, entity_id: first.message_id },
  ];
  const edited = { ...first, text: 'Исправлено', content_version: 2, updated_seq: third.created_seq,
    reactions: [{ emoji_id: 'like', count: 1, mine: false }] };
  const delta = { ...page([second, third]), events, messages: [edited] };
  const applied = applyEvents(history, chat, delta);
  assert.deepEqual(applied?.items, [edited]);
  assert.equal(applyEvents(history, chat, { ...delta, messages: [first] }), null);
  const deleted = { ...first, text: '', updated_seq: '9007199254740995', content_version: 3,
    deleted_at: '2026-12-13T10:01:00Z' };
  assert.deepEqual(applyEvents({ ...history, items: [deleted] }, chat, delta)?.items, [deleted]);
  const remove = { ...delta, events: [events[0], { ...events[1], kind: 'message.deleted' }],
    messages: [{ ...deleted, updated_seq: third.created_seq }] };
  assert.equal(applyEvents(history, chat, remove)?.items[0].text, '');
  assert.equal(applyEvents(history, chat, { ...remove, messages: [edited] }), null);
});

test('a reaction to a row on an earlier unloaded page does not skip a whole span of history', () => {
  const older = { ...makeMessage(11, '10'), updated_seq: second.created_seq };
  const delta = { ...page([second]), messages: [older],
    events: [{ kind: 'reaction.changed', entity_id: older.message_id, seq: second.created_seq }] };
  assert.deepEqual(applyEvents(history, chat, delta), { ...history, snapshot_seq: second.created_seq });
});

test('attachment and sticker events accept empty text, edits retain assets, deletion removes them', () => {
  const attachment = { asset_id: uuid(70), name: 'Фото.jpg', mime: 'image/jpeg', size: 56,
    has_preview: true, height: 16, width: 16, duration: null };
  const photo: Message = { ...second, kind: 'photo', text: '', attachment };
  const sticker: Message = { ...third, kind: 'sticker', text: '', sticker_id: 'hello' };
  assert.deepEqual(applyEvents(history, chat, page([photo, sticker]))?.items, [first, photo, sticker]);
  assert.equal(applyEvents(history, chat, page([{ ...photo, attachment: null }])), null);
  assert.equal(applyEvents(history, chat, page([photo, { ...sticker, text: 'caption' }])), null);
  const update = { ...photo, updated_seq: third.created_seq, content_version: 2, text: 'Парк', caption: 'Парк' };
  const events = [page([photo]).events[0], { kind: 'message.edited', seq: third.created_seq, entity_id: photo.message_id }];
  const delta = { ...page([second, third]), events, messages: [update] };
  assert.deepEqual(applyEvents(history, chat, delta)?.items, [first, update]);
  const deleted = { ...update, text: '', caption: null, deleted_at: '2026-12-13T10:01:00Z' };
  events[1].kind = 'message.deleted';
  assert.equal(applyEvents(history, chat, { ...delta, messages: [deleted] }), null);
  assert.ok(applyEvents(history, chat, { ...delta, messages: [{ ...deleted, attachment: null }] }));
});
