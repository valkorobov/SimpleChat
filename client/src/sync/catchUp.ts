import type { Chat, EventPage, History } from '../api/chat';
import { ApiError } from '../api/transport/http.ts';
import { applyEvents } from './events.ts';
import { mergeHistory } from './outbox.ts';

type Membership = Pick<Chat, 'chat_id' | 'membership_id'>;

interface Feed {
  cached(): History | undefined;
  publish(page: History): void;
  snapshot(): Promise<History>;
  events(after: string): Promise<EventPage>;
}

function checkMember(chat: Membership, page: History | EventPage) {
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
    const updated = applyEvents(stored, chat.chat_id, delta);
    if (!updated) break;
    if (!delta.has_more) return updated;
    // Keep progress across a failure on the next page, including cancellation.
    feed.publish(updated);
    history = updated;
  }
  // Discard the old server snapshot, including any previously loaded older pages.
  // Drafts and pending commands live outside of this cache.
  const before = feed.cached();
  const snapshot = await feed.snapshot();
  checkMember(chat, snapshot);
  const current = feed.cached();
  if (!current || current === before) return snapshot;
  checkMember(chat, current);
  // A receipt can arrive after the server took this snapshot. Keep both new
  // sends and newer versions of rows that remain in the replacement page.
  const prior = new Set(before?.items.map(row => row.message_id));
  const visible = new Set(snapshot.items.map(row => row.message_id));
  const receipts = current.items.filter(row => row.chat_id === chat.chat_id && (
    (visible.has(row.message_id) && BigInt(row.updated_seq) > BigInt(snapshot.snapshot_seq)) ||
    (row.client_message_id && !prior.has(row.message_id) && BigInt(row.created_seq) > BigInt(snapshot.snapshot_seq))));
  return receipts.length ? { ...snapshot, items: mergeHistory(snapshot.items, receipts) } : snapshot;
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
    return { ...stored, items: mergeHistory(stored.items, page.items), has_more: page.has_more };
  }
  throw new ApiError(409, 'stale_history');
}
