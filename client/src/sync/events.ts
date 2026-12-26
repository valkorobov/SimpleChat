import type { History, EventPage, Message, MessageContext } from '../api/chat';
import { mergeHistory } from './outbox.ts';
import { ReplyCache } from './replies.ts';

const uuid = (id: unknown) => typeof id === 'string' &&
  /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(id);

const utcTime = (value: unknown) => typeof value === 'string' &&
  /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$/.test(value) &&
  Number.isFinite(Date.parse(value));

function sequence(value: unknown): bigint | null {
  if (typeof value !== 'string' || !/^(?:0|[1-9]\d{0,18})$/.test(value)) return null;
  const seq = BigInt(value);
  return seq <= 9223372036854775807n ? seq : null;
}

function validQuote(row: Message, last: bigint) {
  const quote = row.reply_to;
  if (quote == null) return true;
  if (row.deleted_at || !uuid(quote.message_id) || row.message_id === quote.message_id) return false;
  const created = sequence(quote.created_seq);
  const updated = sequence(quote.updated_seq);
  if (!created || created >= BigInt(row.created_seq) || !updated || updated < created || updated > last) return false;
  if ('deleted_at' in quote) return utcTime(quote.deleted_at) &&
    Object.keys(quote).every(key => ['message_id', 'created_seq', 'updated_seq', 'deleted_at'].includes(key));
  return uuid(quote.sender_id) && ['text', 'file', 'photo', 'video', 'sticker'].includes(quote.kind) &&
    typeof quote.text === 'string' && Array.from(quote.text).length <= 160 && !('reply_to' in quote);
}

export function validContext(page: MessageContext, chatId: string, targetId: string) {
  const last = sequence(page?.snapshot_seq);
  if (!last || !Array.isArray(page.items) || page.items.length > 41 ||
    typeof page.has_before !== 'boolean' || typeof page.has_after !== 'boolean') return false;
  const ids = new Set<string>();
  let previous = 0n;
  for (const row of page.items) {
    const created = sequence(row?.created_seq);
    const updated = sequence(row?.updated_seq);
    if (!created || !updated || created <= previous || updated < created || updated > last ||
      row.chat_id !== chatId || !uuid(row.message_id) || ids.has(row.message_id) || !uuid(row.sender_id) ||
      !utcTime(row.created_at) || !['text', 'file', 'photo', 'video', 'sticker'].includes(row.kind) ||
      typeof row.text !== 'string' || (row.deleted_at != null && (!utcTime(row.deleted_at) ||
        row.text || row.attachment || row.sticker_id || row.caption || row.mentions?.length || row.reactions?.length)) ||
      !validQuote(row, last)) return false;
    ids.add(row.message_id);
    previous = created;
  }
  return ids.has(targetId);
}

/** Apply one complete event page or request a fresh snapshot without changing the cache. */
export function applyEvents(history: History, chatId: string, page: EventPage, replies = new ReplyCache()): History | null {
  if (!uuid(chatId) || !uuid(history?.membership_id) || !Array.isArray(history.items) ||
    page?.membership_id !== history.membership_id ||
    !Array.isArray(page.events) || !Array.isArray(page.messages) || page.events.length > 200) return null;

  const after = sequence(history.snapshot_seq);
  const next = sequence(page.next_after);
  const last = sequence(page.last_event_seq);
  if (after === null || next === null || last === null || next !== after + BigInt(page.events.length) ||
    next > last || page.has_more !== (next < last) || (next === after && page.has_more)) return null;

  // Metadata events advance the cursor too, but never refer to a message.
  const references = new Map<string, { created?: string; latest: string; deleted: boolean; edited: boolean }>();
  let cursor = after;
  for (const event of page.events) {
    if (event?.seq !== String(++cursor) || !uuid(event.entity_id)) return null;
    if (event.kind === 'membership.changed' || event.kind === 'chat.updated') continue;
    const prior = references.get(event.entity_id);
    if (prior?.deleted) return null;
    if (event.kind === 'message.created') {
      if (prior) return null;
      references.set(event.entity_id, { created: event.seq, latest: event.seq, deleted: false, edited: false });
    } else if (['message.edited', 'message.deleted', 'reaction.changed'].includes(event.kind)) {
      references.set(event.entity_id, {
        created: prior?.created, latest: event.seq, deleted: event.kind === 'message.deleted',
        edited: !!prior?.edited || event.kind === 'message.edited',
      });
    } else return null;
  }
  if (references.size !== page.messages.length) return null;

  // The message array is keyed by ID and need not be in event order.
  const incoming = new Map<string, History['items'][number]>();
  const positions = new Map<string, string>();
  const commands = new Map<string, string>();
  for (const message of page.messages) {
    const ref = references.get(message?.message_id);
    if (!ref || message.chat_id !== chatId || incoming.has(message.message_id) ||
      !uuid(message.sender_id) || !['text', 'file', 'photo', 'video', 'sticker'].includes(message.kind) ||
      typeof message.text !== 'string' ||
      !utcTime(message.created_at) ||
      !Number.isSafeInteger(message.content_version) || message.content_version < 1) return null;
    const created = sequence(message.created_seq);
    if (created === null || created === 0n || positions.has(message.created_seq) || !validQuote(message, last) ||
      (ref.created ? ref.created !== message.created_seq : created > after)) return null;
    const updated = sequence(message.updated_seq);
    // The entity snapshot may already include changes from a later page.
    if (updated === null || updated > last || (updated <= next && message.updated_seq !== ref.latest)) return null;
    if (message.deleted_at != null) {
      if (!utcTime(message.deleted_at) || message.text || message.reactions?.length || message.mentions?.length ||
        message.attachment || message.sticker_id || message.caption ||
        message.content_version < 2 || (!ref.deleted && updated <= next)) return null;
    } else {
      if (ref.deleted || message.text.includes('\0') || (ref.edited && message.content_version < 2)) return null;
      if (message.kind === 'text') {
        if (!message.text.trim() || Array.from(message.text).length > 4096 ||
          message.attachment || message.sticker_id || message.caption) return null;
      } else if (message.kind === 'sticker') {
        if (typeof message.sticker_id !== 'string' || !message.sticker_id || message.text ||
          message.attachment || message.caption || ref.edited) return null;
      } else {
        const file = message.attachment;
        if (!file || !uuid(file.asset_id) || !Number.isSafeInteger(file.size) || file.size < 1 ||
          typeof file.name !== 'string' || !file.name || !file.mime || typeof file.has_preview !== 'boolean' ||
          message.sticker_id || (message.caption != null && message.caption !== message.text) ||
          Array.from(message.text).length > 1024) return null;
      }
    }
    if (message.updated_seq === message.created_seq) {
      if (message.content_version !== 1) return null;
    } else if (updated < created) return null;
    if (message.client_message_id != null) {
      if (!uuid(message.client_message_id)) return null;
      const key = message.sender_id + '/' + message.client_message_id;
      if (commands.has(key)) return null;
      commands.set(key, message.message_id);
    }
    positions.set(message.created_seq, message.message_id);
    incoming.set(message.message_id, message);
  }

  // A concurrent POST can have installed a receipt ahead of the applied cursor.
  for (const cached of history.items) {
    if (cached?.chat_id !== chatId) return null;
    const row = incoming.get(cached.message_id);
    if (row && (row.created_seq !== cached.created_seq || row.sender_id !== cached.sender_id ||
      (row.client_message_id ?? null) !== (cached.client_message_id ?? null))) return null;
    const position = positions.get(cached.created_seq);
    const command = commands.get(cached.sender_id + '/' + cached.client_message_id);
    if ((position && position !== cached.message_id) || (command && command !== cached.message_id)) return null;
  }
  if (!page.events.length) return history;
  // Old originals can still appear in a visible reply, a draft or an open window.
  replies.observe(history.items);
  replies.observe(page.messages);
  // Updating an old, unloaded row must not move the pagination boundary past
  // pages we have never seen. Its latest state will come with those pages.
  const first = history.has_more && history.items.length ? BigInt(history.items[0].created_seq) : 0n;
  const visible = page.messages.filter(row => BigInt(row.created_seq) >= first);
  return { ...history, snapshot_seq: page.next_after, items: replies.resolve(mergeHistory(history.items, visible)) };
}
