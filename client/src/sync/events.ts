import type { History, EventPage } from '../api/chat';
import { mergeHistory } from './outbox.ts';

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

/** Apply one complete event page or request a fresh snapshot without changing the cache. */
export function applyEvents(history: History, chatId: string, page: EventPage): History | null {
  if (!uuid(chatId) || !uuid(history?.membership_id) || !Array.isArray(history.items) ||
    page?.membership_id !== history.membership_id ||
    !Array.isArray(page.events) || !Array.isArray(page.messages) || page.events.length > 200) return null;

  const after = sequence(history.snapshot_seq);
  const next = sequence(page.next_after);
  const last = sequence(page.last_event_seq);
  if (after === null || next === null || last === null || next !== after + BigInt(page.events.length) ||
    next > last || page.has_more !== (next < last) || (next === after && page.has_more)) return null;

  // Metadata events advance the cursor too, but never refer to a message.
  const references = new Map<string, string>();
  let cursor = after;
  for (const event of page.events) {
    if (event?.seq !== String(++cursor) || !uuid(event.entity_id)) return null;
    if (event.kind === 'membership.changed' || event.kind === 'chat.updated') continue;
    if (event.kind !== 'message.created' || references.has(event.entity_id)) return null;
    references.set(event.entity_id, event.seq);
  }
  if (references.size !== page.messages.length) return null;

  // The message array is keyed by ID and need not be in event order.
  const incoming = new Map<string, History['items'][number]>();
  const positions = new Map<string, string>();
  const commands = new Map<string, string>();
  for (const message of page.messages) {
    if (message?.chat_id !== chatId || !references.has(message.message_id) ||
      message.created_seq !== references.get(message.message_id) || incoming.has(message.message_id) ||
      !uuid(message.sender_id) || message.kind !== 'text' || typeof message.text !== 'string' ||
      !message.text.trim() || message.text.includes('\0') || Array.from(message.text).length > 4096 ||
      !utcTime(message.created_at) ||
      !Number.isSafeInteger(message.content_version) || message.content_version < 1) return null;
    const updated = sequence(message.updated_seq);
    // The entity snapshot may already include changes from a later page.
    if (updated === null || updated > last) return null;
    if (message.updated_seq === message.created_seq) {
      if (message.content_version !== 1) return null;
    } else if (updated <= next) return null;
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
  return { ...history, snapshot_seq: page.next_after, items: mergeHistory(history.items, page.messages) };
}
