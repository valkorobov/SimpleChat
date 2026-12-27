import type { Chat, Message, ReadState } from '../api/chat';

export type OutgoingStatus = 'sent' | 'read' | 'readInGroup';

// Spans cover our own messages only. The local cursor also advances on other
// devices and when joining a group, so it can never confirm an outgoing read.
export function outgoingStatus(
  chat: Pick<Chat, 'kind' | 'read_receipts'>,
  message: Pick<Message, 'sender_id' | 'created_seq' | 'deleted_at'> | null,
  accountId: string,
): OutgoingStatus | undefined {
  if (chat.kind === 'saved' || !message || message.deleted_at || message.sender_id !== accountId) return;
  const spans = chat.read_receipts;
  if (!spans?.length) return 'sent';
  const seq = BigInt(message.created_seq);
  // The server returns sorted, disjoint spans. Long histories can have many
  // gaps, so avoid scanning every span for every visible bubble.
  let low = 0, high = spans.length;
  while (low < high) {
    const mid = Math.floor((low + high) / 2);
    const span = spans[mid];
    if (seq <= BigInt(span.after_seq)) high = mid;
    else if (seq > BigInt(span.through_seq)) low = mid + 1;
    else return chat.kind === 'group' ? 'readInGroup' : 'read';
  }
  return 'sent';
}

// Only a response for this exact event snapshot can replace its unread count.
export function applyRead(chat: Chat, state: ReadState): Chat {
  if (state.membership_id !== chat.membership_id || state.last_event_seq !== chat.last_event_seq ||
    BigInt(state.last_read_seq) <= BigInt(chat.last_read_seq)) return chat;
  return { ...chat, last_read_seq: state.last_read_seq, unread_count: state.unread_count };
}

// A list fetch started before the PUT can arrive after it. Keep the newer read
// for the same snapshot, while the list still owns membership changes and order.
export function mergeChatList(stored: Chat[], incoming: Chat[], atRequestStart: Chat[] = []) {
  const starting = new Map(atRequestStart.map(row => [row.membership_id, row.last_event_seq]));
  const prior = new Map(stored.map(chat => [chat.membership_id, chat]));
  return incoming.map(chat => {
    const old = prior.get(chat.membership_id);
    if (!old || old.chat_id !== chat.chat_id) return chat;
    if (BigInt(old.last_event_seq) > BigInt(chat.last_event_seq)) {
      // If the high watermark already existed before this serial GET started, it
      // is a server rollback. A later local change still wins over a delayed GET.
      return starting.get(chat.membership_id) === old.last_event_seq ? chat : old;
    }
    return applyRead(chat, old);
  });
}

// Keep just the greatest observed position while one PUT is in flight.
export class ReadPositions {
  private readonly pending = new Map<string, string>();
  private readonly sending = new Set<string>();

  observe(chat: Chat, seq: string) {
    const target = this.pending.get(chat.membership_id);
    if (BigInt(seq) <= BigInt(chat.last_read_seq) || (target && BigInt(seq) <= BigInt(target))) return false;
    this.pending.set(chat.membership_id, seq);
    return true;
  }

  take(chat: Chat) {
    const id = chat.membership_id;
    const seq = this.pending.get(id);
    if (!seq || this.sending.has(id)) return;
    if (BigInt(seq) <= BigInt(chat.last_read_seq)) {
      this.pending.delete(id);
      return;
    }
    this.sending.add(id);
    return seq;
  }

  finish(id: string, confirmed?: string) {
    this.sending.delete(id);
    const target = this.pending.get(id);
    if (target && confirmed && BigInt(target) <= BigInt(confirmed)) this.pending.delete(id);
  }

  forget(id: string) {
    this.pending.delete(id);
    this.sending.delete(id);
  }

  clear() {
    this.pending.clear();
    this.sending.clear();
  }
}
