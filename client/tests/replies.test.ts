import assert from 'node:assert/strict';
import test from 'node:test';
import type { EventPage, History, Message, MessageContext } from '../src/api/chat';
import { ApiError } from '../src/api/transport/http.ts';
import { catchUp, prependHistory, readContext } from '../src/sync/catchUp.ts';
import { applyEvents } from '../src/sync/events.ts';
import type { Media } from '../src/sync/media';
import { Outbox, sendBody } from '../src/sync/outbox.ts';
import { preview, ReplyCache } from '../src/sync/replies.ts';

const chat = { chat_id: crypto.randomUUID(), membership_id: crypto.randomUUID() };
const session = { accountId: crypto.randomUUID(), sessionId: 'session' };
const member = { chatId: chat.chat_id, membershipId: chat.membership_id };
const access = { ...session, ...member, canSend: true, canReply: true };
const now = '2026-12-13T10:00:00Z';
const message = (seq: string, text: string): Message => ({
  message_id: crypto.randomUUID(), chat_id: chat.chat_id, sender_id: session.accountId,
  created_seq: seq, updated_seq: seq, content_version: 1, kind: 'text', text,
  can_edit: true, can_delete: true, created_at: now,
});
const parent = message('1', 'Исходное сообщение');
const targetId = parent.message_id;
const child = { ...message('2', 'Ответ'), reply_to: preview(parent) };
const edited = { ...parent, text: 'Новый текст', updated_seq: '3', content_version: 2 };
const deleted = { ...edited, text: '', updated_seq: '4', content_version: 3, deleted_at: now };
const history: History = {
  membership_id: chat.membership_id, has_more: true, items: [child], snapshot_seq: '2',
};
const context: MessageContext = {
  membership_id: chat.membership_id, has_before: false, has_after: true, items: [parent, child], snapshot_seq: '2',
};
const delta = (row: Message): EventPage => ({
  membership_id: chat.membership_id, has_more: false, next_after: row.updated_seq, last_event_seq: row.updated_seq,
  events: [{ kind: row.deleted_at ? 'message.deleted' : 'message.edited', seq: row.updated_seq, entity_id: row.message_id }],
  messages: [row],
});
const command = { ...member, id: crypto.randomUUID(), text: 'Ответ', replyToId: targetId };

test('draft previews are bounded by code points, one level deep and free of private metadata', () => {
  const attachment = {
    asset_id: crypto.randomUUID(), size: 10, mime: 'image/jpeg', name: 'photo.jpg',
    has_preview: true, duration: null, width: 10, height: 10,
  };
  const emoji = '📍'.repeat(160);
  const quote = preview({ ...child, client_message_id: command.id, kind: 'photo', attachment, text: emoji + 'я' });
  assert.ok('text' in quote);
  assert.equal(quote.text, emoji);
  assert.equal(quote.kind, 'photo');
  assert.equal('attachment' in quote || 'client_message_id' in quote || 'reply_to' in quote, false);
  assert.deepEqual(preview(deleted), { message_id: targetId, created_seq: '1', updated_seq: '4', deleted_at: now });
});

test('a list deletion hides the original, context and quote before the next page of events', () => {
  const cache = new ReplyCache();
  cache.select(parent);
  cache.acceptContext(context, new AbortController().signal);
  const items = cache.applyDeletion(deleted, [parent, child]);
  assert.equal(items[0].text, '');
  assert.equal(items[0].updated_seq, parent.updated_seq);
  assert.equal(items[1].reply_to && 'deleted_at' in items[1].reply_to, true);
  assert.equal(cache.contextMessage(targetId)?.text, '');
  assert.equal(cache.resolve([edited, child])[0].text, '');
  assert.deepEqual(cache.resolve([deleted, child])[1].reply_to, preview(deleted));
});

test('editing or deleting an older original updates visible replies, drafts and context without filling a gap', () => {
  const cache = new ReplyCache();
  assert.ok(cache.select(parent));
  const visit = new AbortController().signal;
  cache.acceptContext(context, visit);
  const changed = applyEvents(history, chat.chat_id, delta(edited), cache);
  assert.ok(changed);
  assert.deepEqual(changed.items, [{ ...child, reply_to: preview(edited) }]);
  assert.equal(changed.has_more, true);
  assert.equal(cache.draft, targetId);
  assert.deepEqual(cache.get(targetId), preview(edited));
  assert.deepEqual(cache.contextMessage(targetId), edited);
  const removed = applyEvents(changed, chat.chat_id, delta(deleted), cache);
  assert.ok(removed);
  assert.deepEqual(removed.items, [{ ...child, reply_to: preview(deleted) }]);
  assert.equal(removed.snapshot_seq, '4');
  assert.equal(cache.select(parent), false);
  assert.equal(cache.select(deleted), false);
  cache.observe([parent, child, edited]);
  assert.deepEqual(cache.resolve([child]), removed.items);
  assert.deepEqual(cache.get(targetId), preview(deleted));
  assert.deepEqual(cache.contextMessage(targetId), deleted);
  assert.deepEqual(cache.contextMessage(child.message_id)?.reply_to, preview(deleted));
  cache.close(new AbortController().signal);
  assert.ok(cache.contextMessage(targetId));
  cache.close(visit);
  assert.equal(cache.contextMessage(targetId), undefined);
  cache.draft = undefined;
  cache.resolve([]);
  assert.equal(cache.get(targetId), undefined);
});

test('a malformed page cannot partially update a quote or a context row', () => {
  const cache = new ReplyCache();
  cache.acceptContext(context, new AbortController().signal);
  cache.resolve([child]);
  const extra = message('4', 'Ещё ответ');
  const page: EventPage = {
    ...delta(edited), next_after: '4', last_event_seq: '4',
    events: [...delta(edited).events, { kind: 'message.created', seq: '4', entity_id: extra.message_id }],
    messages: [edited, extra],
  };
  for (const quote of [
    { ...preview(parent), updated_seq: '5' },
    { ...preview(parent), created_seq: '4' },
    { ...preview(deleted), text: 'Старый текст' },
    { ...preview(parent), message_id: extra.message_id },
    { ...preview(parent), reply_to: preview(edited) },
  ]) {
    assert.equal(applyEvents(history, chat.chat_id, { ...page, messages: [edited, { ...extra, reply_to: quote }] }, cache), null);
  }
  assert.equal(applyEvents(history, chat.chat_id, { ...page, messages: [edited, edited] }, cache), null);
  assert.deepEqual(cache.get(targetId), preview(parent));
  assert.equal(cache.contextMessage(targetId), parent);
  assert.ok(applyEvents(history, chat.chat_id, page, cache));
  assert.deepEqual(cache.get(targetId), preview(edited));
});

test('older pages and repeated receipts reconcile quote versions independently of the reply version', async () => {
  const latest = { ...child, reply_to: preview(edited) };
  const page = await prependHistory(chat, () => history, async () => ({
    ...history, items: [edited, latest], has_more: false, snapshot_seq: '3',
  }));
  assert.deepEqual(page, { ...history, items: [edited, latest], has_more: false });
  const cache = new ReplyCache();
  cache.resolve([child]);
  cache.observe([latest]);
  assert.deepEqual(cache.resolve([child]), [latest]);
  cache.observe([child]);
  assert.deepEqual(cache.resolve([child]), [latest]);
  const high = { ...edited, updated_seq: '9007199254740993', text: 'Последняя версия' };
  const lower = { ...edited, updated_seq: '9007199254740992' };
  cache.observe([lower, high, lower]);
  assert.deepEqual(cache.get(targetId), preview(high));
});

test('a cursor reset drops old previews, keeping only active IDs until an authorized context arrives', async () => {
  const queue = new Outbox(session);
  queue.enqueue({ ...command, replyToId: child.message_id }, false);
  const cache = new ReplyCache(() => queue.list(member.chatId));
  cache.select(parent);
  cache.acceptContext(context, new AbortController().signal);
  cache.resolve([child]);
  const replacement = { ...history, items: [message('5', 'Новое')], snapshot_seq: '5' };
  const result = await catchUp(chat, {
    replies: cache, cached: () => history, publish: () => assert.fail(),
    events: async () => { throw new ApiError(410, 'cursor_expired'); },
    snapshot: async () => replacement,
  });
  assert.deepEqual(result, replacement);
  assert.equal(cache.revision, 1);
  assert.equal(cache.contextMessage(targetId), undefined);
  assert.equal(cache.get(targetId), undefined);
  assert.deepEqual(cache.missing(), [targetId, child.message_id]);
  cache.observe([child]);
  assert.equal(cache.get(targetId), undefined);
  const fresh = await readContext(chat, targetId, () => result, async () => ({
    ...context, items: [deleted, { ...child, reply_to: preview(deleted) }], snapshot_seq: '6',
  }));
  cache.acceptContext(fresh);
  cache.resolve(result.items);
  assert.deepEqual(cache.missing(), []);
  assert.deepEqual(cache.get(targetId), preview(deleted));
  assert.deepEqual(cache.get(child.message_id), preview(child));
  assert.equal(cache.contextMessage(targetId), undefined);
  queue.remove(command.id);
  cache.resolve(result.items);
  assert.equal(cache.get(child.message_id), undefined);
  assert.deepEqual(result, replacement);
});

test('a context read validates the target, membership, chat, order and snapshot without touching the feed', async () => {
  for (const invalid of [
    { ...context, items: [child] },
    { ...context, items: [{ ...parent, chat_id: crypto.randomUUID() }] },
    { ...context, items: [child, parent] },
    { ...context, items: [parent, parent] },
    { ...context, items: [edited] },
  ]) {
    await assert.rejects(readContext(chat, targetId, () => history, async () => invalid), { code: 'invalid_context' });
  }
  await assert.rejects(readContext(chat, targetId, () => history, async () => ({
    ...context, membership_id: crypto.randomUUID(),
  })), { code: 'stale_membership' });
  const current = { ...history, snapshot_seq: '4' };
  const fresh = { ...context, snapshot_seq: '5', items: [deleted] };
  let requests = 0;
  assert.equal(await readContext(chat, targetId, () => current, async () => ++requests === 1 ? context : fresh), fresh);
  assert.equal(requests, 2);
  assert.deepEqual(current, { ...history, snapshot_seq: '4' });
  await assert.rejects(readContext(chat, targetId, () => current, async () => context), { code: 'stale_history' });
});

test('all message kinds retain their target and command on reconciliation and require explicit unlinking after 409', () => {
  const kinds: Array<Media | undefined> = [
    undefined,
    { kind: 'photo', asset_id: 'photo-id', name: 'img.jpg' },
    { kind: 'file', asset_id: 'file-id', name: 'file.txt' },
    { kind: 'video', asset_id: 'video-id', name: 'movie.mp4' },
    { kind: 'sticker', sticker_id: 'cat', label: 'Кот' },
  ];
  for (const media of kinds) {
    const queue = new Outbox(session);
    const text = media?.kind === 'sticker' ? '' : '@anya';
    const mentions = media ? undefined : [{ account_id: session.accountId, start: 0, end: 5 }];
    const item = queue.enqueue({ ...command, text, media, mentions }, true);
    assert.ok(item);
    const body = sendBody(item);
    assert.equal(body.kind, media?.kind ?? 'text');
    assert.equal(body.reply_to_message_id, targetId);
    queue.failed(item.id, true);
    assert.equal(queue.withoutReply(item.id, 'other', true), null);
    assert.equal(queue.retry(item.id), null);
    const retry = queue.reconcile(access, []);
    assert.deepEqual(retry, [item]);
    assert.deepEqual(sendBody(retry[0]), body);
    queue.replyDeleted(item.id);
    assert.equal(queue.list()[0].status, 'replyDeleted');
    assert.deepEqual(queue.reconcile(access, []), []);
    assert.equal(queue.retry(item.id), null);
    assert.equal(queue.withoutReply(item.id, item.id, true), null);
    const unlinked = queue.withoutReply(item.id, 'new-command', false);
    assert.ok(unlinked);
    assert.deepEqual(queue.list(), [unlinked]);
    assert.equal(unlinked.status, 'offline');
    assert.equal(unlinked.replyToId, undefined);
    const { reply_to_message_id, ...original } = body;
    assert.deepEqual(sendBody(unlinked), { ...original, client_message_id: 'new-command' });
  }
});

test('a rejected target cannot be restored by a late receipt before the deletion event', () => {
  const cache = new ReplyCache();
  cache.resolve([child]);
  cache.reject(targetId);
  cache.observe([parent, child]);
  assert.equal(cache.get(targetId), undefined);
  assert.equal(cache.select(parent), false);
  cache.observe([deleted]);
  assert.deepEqual(cache.get(targetId), preview(deleted));
});

test('a lost confirmation is reconciled first, and an older server cannot silently send an unlinked reply', () => {
  const queue = new Outbox(session);
  queue.enqueue(command, true);
  queue.failed(command.id, true);
  const legacy = { ...access, canReply: false };
  assert.deepEqual(queue.reconcile(legacy, []), []);
  assert.equal(queue.retry(command.id), null);
  assert.equal(queue.withoutReply(command.id, 'other', true), null);
  assert.deepEqual(queue.reconcile(legacy, [{ ...child, client_message_id: command.id }]), []);
  assert.deepEqual(queue.list(), []);
  queue.enqueue(command, false);
  queue.retain(session, [{ ...chat, membership_id: crypto.randomUUID() }]);
  assert.deepEqual(queue.list(), []);
});

test('a concurrent receipt for an original outside the replacement page survives cursor reset', async () => {
  for (const updated of [edited, deleted]) {
    const cache = new ReplyCache();
    let stored = { ...history, items: cache.resolve([parent, child]), has_more: false };
    const page = await catchUp(chat, {
      replies: cache, cached: () => stored, publish: () => assert.fail(),
      events: async () => { throw new ApiError(410, 'cursor_expired'); },
      snapshot: async () => {
        cache.observe([updated]);
        stored = { ...stored, items: cache.resolve([updated, child]) };
        return history;
      },
    });
    assert.deepEqual(page, { ...history, items: [{ ...child, reply_to: preview(updated) }] });
    assert.deepEqual(cache.get(targetId), preview(updated));
  }
});

test('a context observed during snapshot replacement can update a quote without advancing either cursor', async () => {
  const cache = new ReplyCache();
  cache.resolve(history.items);
  const page = await catchUp(chat, {
    replies: cache, cached: () => history, publish: () => assert.fail(),
    events: async () => { throw new ApiError(410, 'cursor_expired'); },
    snapshot: async () => {
      cache.acceptContext({ ...context, items: [deleted], snapshot_seq: '4' });
      return history;
    },
  });
  assert.deepEqual(page, { ...history, items: [{ ...child, reply_to: preview(deleted) }] });
  assert.deepEqual(cache.get(targetId), preview(deleted));
});

test('a rejected original is hidden in open and delayed windows and the ordinary feed before events arrive', () => {
  const cache = new ReplyCache();
  cache.resolve(history.items);
  cache.acceptContext(context, new AbortController().signal);
  assert.equal(cache.contextMessage(targetId), parent);
  cache.reject(targetId);
  assert.equal(cache.contextMessage(targetId), undefined);
  cache.acceptContext(context, new AbortController().signal);
  const loaded = cache.resolve([parent, child]);
  assert.equal(cache.contextMessage(targetId), undefined);
  assert.deepEqual(cache.visible(loaded), [child]);
  assert.equal(cache.get(targetId), undefined);
  cache.observe([deleted]);
  const final = cache.resolve(loaded);
  assert.equal(cache.contextMessage(targetId)?.deleted_at, now);
  assert.equal(cache.visible(final)[0].deleted_at, now);
  assert.equal(cache.visible(final)[0].text, '');
});

test('a stale older page cannot resurrect an attachment removed in a newer context after returning to the feed', async () => {
  const attachment = {
    asset_id: crypto.randomUUID(), size: 10, mime: 'image/jpeg', name: 'photo.jpg',
    has_preview: true, duration: null, width: 10, height: 10,
  };
  const photo: Message = { ...parent, kind: 'photo', attachment, caption: parent.text };
  const removed: Message = { ...deleted, kind: 'photo' };
  const cache = new ReplyCache();
  let stored = { ...history, items: cache.resolve([{ ...child, reply_to: preview(photo) }]) };
  const page = await prependHistory(chat, () => stored, async () => {
    const signal = new AbortController().signal;
    cache.acceptContext({ ...context, items: [removed], snapshot_seq: '4' }, signal);
    stored = { ...stored, items: cache.resolve(stored.items) };
    cache.close(signal);
    return { ...history, items: [photo], has_more: false };
  });
  assert.ok(page);
  const items = cache.resolve(page.items);
  assert.equal(page.snapshot_seq, history.snapshot_seq);
  assert.equal(items.length, 2);
  assert.equal(items[0].deleted_at, now);
  assert.equal(items[0].text, '');
  assert.equal(items[0].attachment, undefined);
  assert.equal(items[0].caption, undefined);
  assert.deepEqual(items[1].reply_to, preview(removed));
  cache.acceptContext({ ...context, items: [photo] }, new AbortController().signal);
  assert.equal(cache.contextMessage(targetId)?.deleted_at, now);
  assert.equal(cache.contextMessage(targetId)?.attachment, undefined);
  const confirmed = applyEvents({ ...page, snapshot_seq: '3', items }, chat.chat_id, delta(removed), cache);
  assert.deepEqual(confirmed?.items[0], removed);
});
