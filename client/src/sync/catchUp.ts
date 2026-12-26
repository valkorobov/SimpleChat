import type { Chat, EventPage, History, MessageContext } from '../api/chat';
import { ApiError } from '../api/transport/http.ts';
import { applyEvents, validContext } from './events.ts';
import { mergeHistory } from './outbox.ts';
import { ReplyCache } from './replies.ts';

type Membership = Pick<Chat, 'chat_id' | 'membership_id'>;

interface Feed {
  replies?: ReplyCache;
  cached(): History | undefined;
  publish(page: History): void;
  snapshot(): Promise<History>;
  events(after: string): Promise<EventPage>;
}

function checkMember(chat: Membership, page: History | EventPage | MessageContext) {
  if (page.membership_id !== chat.membership_id) throw new ApiError(409, 'stale_membership');
}

// In cached history, snapshot_seq is the contiguous applied cursor. Only a
// complete page or a new snapshot can advance it, never a POST receipt or hint.
export async function catchUp(chat: Membership, feed: Feed): Promise<History> {
  let history = feed.cached();
  while (history) {
    checkMember(chat, history);
    let delta: EventPage;
    try {
      delta = await feed.events(history.snapshot_seq);
    } catch (error) {
      if (error instanceof ApiError && error.status === 410 && error.code === 'cursor_expired') break;
      throw error;
    }
    if (delta?.membership_id) checkMember(chat, delta);
    // A concurrent POST or upward scroll may have added rows while the GET was pending.
    const stored = feed.cached() ?? history;
    const updated = applyEvents(stored, chat.chat_id, delta, feed.replies);
    if (!updated) break;
    if (!delta.has_more) return updated;
    // Keep progress across a failure on the next page, including cancellation.
    feed.publish(updated);
    history = updated;
  }
  // Discard the old server snapshot, including any previously loaded older pages.
  // Drafts and pending commands live outside of this cache.
  const before = feed.cached();
  const reset = (feed.replies ?? new ReplyCache()).prepareReset();
  const snapshot = await feed.snapshot();
  checkMember(chat, snapshot);
  const current = feed.cached();
  if (!current || current === before) return reset(snapshot);
  checkMember(chat, current);
  // Keep the new state of older originals without inserting them in the new
  // page. Only new sends or receipts for visible rows belong in that page.
  const prior = new Map(before?.items.map(row => [row.message_id, row.updated_seq]));
  const visible = new Set(snapshot.items.map(row => row.message_id));
  const receipts = current.items.filter(row => row.chat_id === chat.chat_id &&
    prior.get(row.message_id) !== row.updated_seq && BigInt(row.updated_seq) > BigInt(snapshot.snapshot_seq));
  const retained = receipts.filter(row => visible.has(row.message_id) ||
    (row.client_message_id && !prior.has(row.message_id) && BigInt(row.created_seq) > BigInt(snapshot.snapshot_seq)));
  return reset({ ...snapshot, items: mergeHistory(snapshot.items, retained) }, receipts);
}

// A context is a separate, bounded view. Never splice it into the continuous
// history or accept a stale response for events outside its current boundary.
export async function readContext(
  chat: Membership, target: string, current: () => History | undefined, fetch: () => Promise<MessageContext>,
) {
  for (let attempt = 0; attempt < 2; attempt++) {
    const page = await fetch();
    checkMember(chat, page);
    const stored = current();
    if (stored) checkMember(chat, stored);
    if (!validContext(page, chat.chat_id, target)) throw new ApiError(409, 'invalid_context');
    if (!stored || BigInt(page.snapshot_seq) >= BigInt(stored.snapshot_seq)) return page;
  }
  throw new ApiError(409, 'stale_history');
}

// A delayed older page may not restore a version that changed during catch-up.
// Re-read from the same boundary if we lack a current version for comparison.
export async function prependHistory(
  chat: Membership, cached: () => History | undefined, fetch: (before: string) => Promise<History>,
): Promise<History | undefined> {
  const before = cached()?.items[0]?.created_seq;
  if (!before) return;
  for (let attempt = 0; attempt < 2; attempt++) {
    const page = await fetch(before);
    checkMember(chat, page);
    const stored = cached();
    if (!stored || stored.items[0]?.created_seq !== before) return;
    checkMember(chat, stored);
    if (BigInt(page.snapshot_seq) < BigInt(stored.snapshot_seq)) {
      const known = new Set(stored.items.map(row => row.message_id));
      if (page.items.some(row => !known.has(row.message_id))) continue;
    }
    const replies = new ReplyCache();
    replies.observe(page.items);
    return { ...stored, items: replies.resolve(mergeHistory(stored.items, page.items)), has_more: page.has_more };
  }
  throw new ApiError(409, 'stale_history');
}
