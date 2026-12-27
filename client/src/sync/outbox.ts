import type { Draft } from './mentions';
import type { Media } from './media';
import type { components } from '../api/generated/schema';

type Session = Readonly<{ accountId: string; sessionId: string }>;
type Membership = Readonly<{ chat_id: string; membership_id: string }>;
type Forward = Readonly<Omit<components['schemas']['SendForwardBody'], 'kind' | 'client_message_id'>>;
type Command = Readonly<{ chatId: string; membershipId: string; id: string; forward?: Forward; media?: Media; replyToId?: string } & Draft>;
type Receipt = Readonly<{
  chat_id: string;
  sender_id: string;
  client_message_id?: string | null;
}>;

export type Pending = Command & Readonly<{
  createdAt: number;
  status: 'sending' | 'offline' | 'uncertain' | 'failed' | 'replyDeleted';
}>;

/** Retries serialize the original command, never the current draft or quote. */
export function sendBody(item: Pending) {
  const { media, id: client_message_id, text, mentions, replyToId } = item;
  if (item.forward) return { kind: 'forward' as const, client_message_id, ...item.forward };
  const body: components['schemas']['SendTextBody' | 'SendMediaBody' | 'SendStickerBody' | 'SendVoiceBody'] =
    !media ? { client_message_id, kind: 'text', text, mentions }
    : media.kind === 'sticker' ? { client_message_id, kind: 'sticker', sticker_id: media.sticker_id }
    : media.kind === 'voice' ? { client_message_id, kind: 'voice', asset_id: media.asset_id }
    : { client_message_id, kind: media.kind, asset_id: media.asset_id, caption: text.trim() ? text : null };
  if (replyToId) body.reply_to_message_id = replyToId;
  return body;
}

type Entry = {
  item: Pending;
  canRetry: boolean;
  retried: boolean;
};

const CAPACITY = 20;
const MAX_AGE_MS = 15 * 60_000;

/** One in-memory queue per session. Only the caller performs network I/O. */
export class Outbox {
  private readonly owner: Session;
  private readonly now: () => number;
  private readonly entries = new Map<string, Entry>();
  private expired = 0;

  constructor(owner: Session, now: () => number = Date.now) {
    this.owner = { ...owner };
    this.now = now;
  }

  enqueue(command: Command, online: boolean): Pending | null {
    this.prune();
    if (this.entries.size >= CAPACITY || this.entries.has(command.id)) return null;
    const text = command.text.replace(/\r\n?/g, '\n');
    if (command.forward && (text || command.media || command.replyToId || command.mentions?.length ||
      command.chatId === command.forward.source_chat_id)) return null;
    if ((!command.forward && !command.media && !text.trim()) || text.includes('\0') ||
      Array.from(text).length > (command.media ? 1024 : 4096) ||
      ((command.media?.kind === 'sticker' || command.media?.kind === 'voice') && text)) return null;
    const { id, chatId, membershipId } = command;
    const item: Pending = {
      id, chatId, membershipId, text, createdAt: this.now(), status: online ? 'sending' : 'offline',
      ...(command.forward ? { forward: { ...command.forward } } : {}),
      ...(command.replyToId ? { replyToId: command.replyToId } : {}),
      ...(command.media ? { media: { ...command.media } } :
        command.mentions?.length ? { mentions: command.mentions.map(value => ({ ...value })) } : {}),
    };
    this.entries.set(item.id, { item, canRetry: false, retried: false });
    return item;
  }

  list(chatId?: string): Pending[] {
    this.prune();
    return Array.from(this.entries.values(), entry => entry.item)
      .filter(item => chatId === undefined || item.chatId === chatId);
  }

  pausePreparation(id: string) {
    const entry = this.entries.get(id);
    if (entry?.item.forward) entry.item = { ...entry.item, status: 'offline' };
  }

  failed(id: string, uncertain: boolean): void {
    this.prune();
    const entry = this.entries.get(id);
    if (!entry || entry.item.status !== 'sending') return;
    entry.canRetry = false;
    entry.item = { ...entry.item, status: uncertain && !entry.retried ? 'uncertain' : 'failed' };
  }

  /** Only a definitive rejection can authorize replacing an idempotency key. */
  replyDeleted(id: string) {
    this.prune();
    const entry = this.entries.get(id);
    if (!entry?.item.replyToId || entry.item.status !== 'sending') return;
    entry.canRetry = false;
    entry.item = { ...entry.item, status: 'replyDeleted' };
  }

  withoutReply(id: string, newId: string, online: boolean): Pending | null {
    this.prune();
    const item = this.entries.get(id)?.item;
    if (item?.status !== 'replyDeleted' || this.entries.has(newId)) return null;
    const { chatId, membershipId, text, media, mentions } = item;
    // Replace in place even at capacity. The original command was already validated.
    this.entries.delete(id);
    return this.enqueue({ chatId, membershipId, id: newId, text, media, mentions }, online);
  }

  /** Manual retry is enabled only after a successful history and access check. */
  retry(id: string): Pending | null {
    this.prune();
    const entry = this.entries.get(id);
    if (!entry?.canRetry) return null;
    return this.resend(entry);
  }

  /** Call after a complete, successful chat list fetch, never with partial results. */
  retain(session: Session, memberships: readonly Membership[]): void {
    if (!this.matches(session)) return;
    const current = new Map(memberships.map(m => [m.chat_id, m.membership_id]));
    for (const { item } of this.entries.values()) {
      if (current.get(item.chatId) !== item.membershipId ||
        (item.forward && current.get(item.forward.source_chat_id) !== item.forward.source_membership_id)) this.remove(item.id);
    }
  }

  /** The returned commands have already transitioned to 'sending'. */
  reconcile(
    access: Session & { chatId: string; membershipId: string; canSend: boolean; canReply?: boolean },
    messages: readonly Receipt[],
  ): Pending[] {
    if (!this.matches(access)) return [];
    const confirmed = new Set<string>();
    for (const msg of messages) {
      if (msg.chat_id === access.chatId && msg.sender_id === access.accountId && msg.client_message_id) {
        confirmed.add(msg.client_message_id);
      }
    }
    const resend: Pending[] = [];
    for (const entry of this.entries.values()) {
      const { item } = entry;
      if (item.chatId !== access.chatId) continue;
      if (item.membershipId !== access.membershipId || confirmed.has(item.id)) {
        this.remove(item.id);
      } else if (item.status !== 'sending' && item.status !== 'replyDeleted') {
        entry.canRetry = access.canSend && (!item.replyToId || access.canReply === true);
        if (item.status === 'uncertain') {
          if (entry.canRetry) resend.push(this.resend(entry));
          else entry.item = { ...item, status: 'failed' };
        }
      }
    }
    return resend;
  }

  remove(id: string): void {
    this.entries.delete(id);
  }

  clear(): void {
    this.entries.clear();
    this.expired = 0;
  }

  /** Drain expiry notices, including items already dropped during another operation. */
  expire(): number {
    this.prune();
    const count = this.expired;
    this.expired = 0;
    return count;
  }

  private prune(): void {
    const cutoff = this.now() - MAX_AGE_MS;
    for (const { item } of this.entries.values()) {
      if (item.createdAt <= cutoff) {
        this.remove(item.id);
        this.expired++;
      }
    }
  }

  private matches(session: Session): boolean {
    if (session.accountId !== this.owner.accountId || session.sessionId !== this.owner.sessionId) {
      this.clear();
      return false;
    }
    this.prune();
    return true;
  }

  private resend(entry: Entry): Pending {
    entry.canRetry = false;
    // Sending an offline draft manually is its first network attempt.
    entry.retried ||= entry.item.status !== 'offline';
    entry.item = { ...entry.item, status: 'sending' };
    return entry.item;
  }
}

type Versioned = {
  message_id: string; created_seq: string; updated_seq: string; content_version?: number; deleted_at?: string | null;
};

// Counters are unsigned decimal strings without leading zeros (ADR-005).
function compareSeq(a: string, b: string): number {
  return a.length - b.length || (a < b ? -1 : a > b ? 1 : 0);
}

/** Merge pages, receipts and updates belonging to one chat and membership. */
export function mergeHistory<T extends Versioned>(previous: readonly T[], incoming: readonly T[]): T[] {
  const latest = new Map<string, T>();
  for (const page of [previous, incoming]) {
    for (const msg of page) {
      const known = latest.get(msg.message_id);
      // A quote can announce deletion before we receive the original's full
      // tombstone, including its final content version.
      if (!known || compareSeq(known.updated_seq, msg.updated_seq) < 0 ||
        (known.deleted_at && msg.deleted_at && known.updated_seq === msg.updated_seq &&
          (msg.content_version ?? 0) > (known.content_version ?? 0))) {
        latest.set(msg.message_id, msg);
      }
    }
  }
  return Array.from(latest.values()).sort((a, b) => compareSeq(a.created_seq, b.created_seq));
}
