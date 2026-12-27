import type { Chat, History, Message, MessageContext, Reply } from '../api/chat';
import type { Pending } from './outbox';

/** Project exactly one level. Never copy a file grant, another quote or a command ID. */
export function preview(row: Message): Reply {
  const { message_id, created_seq, updated_seq, deleted_at, sender_id, kind, author } = row;
  const identity = { message_id, created_seq, updated_seq };
  if (deleted_at) return { ...identity, deleted_at };
  return { ...identity, sender_id, kind, author, text: row.attachment?.voice ? 'Голосовое сообщение' : Array.from(row.text).slice(0, 160).join('') };
}

/** One cache per membership. Context rows are never part of the continuous feed. */
export class ReplyCache {
  private readonly targets = new Map<string, Reply>();
  private readonly rejected = new Set<string>();
  private readonly awaitingContext = new Set<string>();
  private readonly window = new Map<string, Message>();
  private readonly pending: () => readonly Pending[];
  private signal?: AbortSignal;
  draft?: string;
  revision = 0;

  constructor(pending: () => readonly Pending[] = () => []) {
    this.pending = pending;
  }

  get(id: string) { return this.awaitingContext.has(id) ? undefined : this.targets.get(id); }
  // Only an ID was persisted. A nested preview in a cached reply cannot
  // authorize sending: require the actual synced original or fresh context.
  restoreDraft(id: string) {
    this.draft = id;
    this.awaitingContext.add(id);
  }

  confirmDraft(items: readonly Message[]) {
    const id = this.draft;
    if (!id || !this.awaitingContext.has(id)) return;
    const row = items.find(row => row.message_id === id);
    if (!row) return;
    this.remember(preview(row));
    this.awaitingContext.delete(id);
  }
  contextMessage(id: string) {
    const row = this.window.get(id);
    return row && !this.rejected.has(id) ? this.project(row) : undefined;
  }
  visible(items: Message[]) {
    // Keep the real pagination boundary while a 409 is waiting for its event.
    return this.rejected.size ? items.filter(row => !this.rejected.has(row.message_id)) : items;
  }

  select(row: Message) {
    if (row.deleted_at || this.rejected.has(row.message_id)) return false;
    this.remember(preview(row));
    const target = this.get(row.message_id);
    if (!target || 'deleted_at' in target) return false;
    this.draft = row.message_id;
    return true;
  }

  // A 409 can arrive before the corresponding deletion event. Hide the text
  // immediately, but do not manufacture a server sequence or deletion time.
  reject(id: string) {
    const target = this.get(id);
    if (target && 'deleted_at' in target) return;
    this.targets.delete(id);
    this.rejected.add(id);
  }

  // The list can confirm a deletion while /events is still unavailable.
  // Keep the last known version until that event supplies the actual sequence.
  applyDeletion(last: NonNullable<Chat['last_message']>, items: Message[]) {
    if (!last.deleted_at) return items;
    const id = last.message_id;
    const row = this.targets.get(id) ?? this.window.get(id) ?? items.find(item => item.message_id === id);
    this.remember({ message_id: id, created_seq: last.created_seq, deleted_at: last.deleted_at,
      updated_seq: row?.updated_seq ?? last.created_seq });
    return this.resolve(items);
  }

  private remember(value: Reply) {
    const id = value.message_id;
    if ('deleted_at' in value) {
      this.rejected.delete(id);
      this.awaitingContext.delete(id);
    }
    if (this.rejected.has(id)) return;
    const known = this.targets.get(id);
    if (!known || ('deleted_at' in value && !('deleted_at' in known)) ||
        (('deleted_at' in value || !('deleted_at' in known)) && BigInt(value.updated_seq) > BigInt(known.updated_seq))) {
      this.targets.set(id, value);
    }
  }

  private localTargets() {
    const ids = new Set<string>();
    if (this.draft) ids.add(this.draft);
    for (const item of this.pending()) if (item.replyToId) ids.add(item.replyToId);
    return ids;
  }

  missing() {
    const ids = this.localTargets();
    for (const id of this.awaitingContext) ids.add(id);
    return [...ids].filter(id => !this.get(id));
  }

  /** Observe the complete validated batch before unloaded messages are discarded. */
  observe(changes: readonly Message[]) {
    const local = this.localTargets();
    for (const row of changes) if (row.reply_to) this.remember(row.reply_to);
    for (const row of changes) {
      const id = row.message_id;
      const known = this.window.get(id);
      if (known && ((!known.deleted_at && BigInt(row.updated_seq) > BigInt(known.updated_seq)) ||
        (row.deleted_at && row.updated_seq === known.updated_seq))) {
        this.window.set(id, row);
      }
      const target = this.targets.get(id);
      if (target ? BigInt(row.updated_seq) > BigInt(target.updated_seq) :
        local.has(id) || this.rejected.has(id) || this.awaitingContext.has(id)) {
        this.remember(preview(row));
      }
    }
  }

  private project(row: Message): Message {
    // A nested tombstone may reach the client before the original's own
    // event. Scrub delayed full rows too, including photos and their captions.
    const own = this.get(row.message_id);
    if (own && 'deleted_at' in own && !row.deleted_at) {
      const { chat_id, sender_id, kind, created_at, content_version, client_message_id } = row;
      return { ...own, chat_id, sender_id, kind, created_at, content_version, client_message_id,
        text: '', can_edit: false, can_delete: false };
    }
    if (!row.reply_to) return row;
    const target = this.get(row.reply_to.message_id);
    return target && target !== row.reply_to ? { ...row, reply_to: target } : row;
  }

  /** The target and the reply have independent versions, even on a repeated POST. */
  resolve(items: Message[]) {
    this.observe(items);
    const keep = this.localTargets();
    const result = this.targets.size ? items.map(row => this.project(row)) : items;
    for (const row of result) {
      if (row.reply_to) keep.add(row.reply_to.message_id);
      if (this.rejected.has(row.message_id)) keep.add(row.message_id);
    }
    for (const [id, row] of this.window) {
      const current = this.project(row);
      if (current.reply_to) keep.add(current.reply_to.message_id);
      if (this.rejected.has(id)) keep.add(id);
      this.window.set(id, current);
    }
    for (const id of this.targets.keys()) if (!keep.has(id)) this.targets.delete(id);
    for (const id of this.rejected) if (!keep.has(id)) this.rejected.delete(id);
    for (const id of this.awaitingContext) if (!keep.has(id)) this.awaitingContext.delete(id);
    return result;
  }

  /** A rollback invalidates earlier versions. Keep only changes observed during the GET. */
  prepareReset() {
    const before = new Map(this.targets);
    return (page: History, receipts: Message[] = []) => {
      const after = [...this.targets.values()].filter(target => target !== before.get(target.message_id) &&
        BigInt(target.updated_seq) > BigInt(page.snapshot_seq));
      this.revision++;
      this.window.clear();
      this.signal = undefined;
      this.targets.clear();
      // A fresh snapshot may contain just a quote of the restored target.
      // Keep requiring a full row or authorized context across this reset.
      const restored = this.draft && this.awaitingContext.has(this.draft) ? this.draft : undefined;
      this.awaitingContext.clear();
      if (restored) this.awaitingContext.add(restored);
      for (const target of after) this.remember(target);
      this.observe(page.items);
      this.observe(receipts);
      const items = this.resolve(page.items);
      // A delayed POST can contain a pre-reset quote. Keep that target hidden
      // until a fresh context confirms it, even if the command is now delivered.
      for (const id of this.missing()) this.awaitingContext.add(id);
      return { ...page, items };
    };
  }

  acceptContext(page: MessageContext, visit?: AbortSignal) {
    if (visit) {
      this.signal = visit;
      this.window.clear();
      for (const row of page.items) this.window.set(row.message_id, row);
    }
    this.observe(page.items);
    for (const row of page.items) this.awaitingContext.delete(row.message_id);
  }

  close(signal: AbortSignal) {
    if (this.signal !== signal) return;
    this.signal = undefined;
    this.window.clear();
  }
}
