import type { Chat, PresenceSnapshot } from '../api/chat';

// Offline values are last-seen instants on the local monotonic clock. The
// difference of the two server timestamps is independent of device clock skew.
export type Presence = 'online' | number;
type Listen = () => void;

export function eligible(chat?: Pick<Chat, 'kind' | 'peer' | 'last_message' | 'blocked' | 'blocked_by_me'>) {
  return chat?.kind === 'direct' && !!chat.peer && !!chat.last_message && !chat.blocked && !chat.blocked_by_me;
}

export function localPresence(snapshot: PresenceSnapshot, receivedAt: number) {
  const values = new Map<string, Presence>();
  const server = Date.parse(snapshot.server_time);
  if (!Number.isFinite(server)) return values;
  for (const { chat_id, online, last_seen_at } of snapshot.items) {
    if (online === true && last_seen_at === null) values.set(chat_id, 'online');
    if (online === false && last_seen_at) {
      const elapsed = server - Date.parse(last_seen_at);
      if (Number.isFinite(elapsed)) values.set(chat_id, receivedAt - Math.max(0, elapsed));
    }
  }
  return values;
}

/** One authorized snapshot per session. A presence hint never reloads messages. */
export class PresenceTracker {
  private contacts = new Set<string>();
  private values = new Map<string, Presence>();
  private listeners = new Set<Listen>();
  private active = false;
  private request?: AbortController;
  private again = false;
  private readonly load: (signal: AbortSignal) => Promise<PresenceSnapshot>;

  constructor(load: (signal: AbortSignal) => Promise<PresenceSnapshot>) {
    this.load = load;
  }

  subscribe = (listener: Listen) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  get = (chat?: Chat) => chat && eligible(chat) ? this.values.get(chat.chat_id) : undefined;

  private replace(next: Map<string, Presence>) {
    this.values = next;
    for (const listener of this.listeners) listener();
  }

  private cancel() {
    this.request?.abort();
    this.request = undefined;
    this.again = false;
  }

  connected(ready: boolean) {
    if (ready === this.active) return;
    this.active = ready;
    if (ready) this.refresh();
    else {
      this.cancel();
      this.replace(new Map());
    }
  }

  reconcile(chats: Chat[]) {
    const next = new Set(chats.filter(eligible).map(chat => chat.chat_id));
    if (this.contacts.size === next.size && [...next].every(id => this.contacts.has(id))) return;
    this.contacts = next;
    // Block/unblock, the first message and account changes invalidate any older GET.
    this.cancel();
    this.replace(new Map([...this.values].filter(([id]) => next.has(id))));
    this.refresh();
  }

  refresh() {
    if (!this.active || !this.contacts.size) return;
    if (this.request) {
      this.again = true;
      return;
    }
    const { signal } = this.request = new AbortController();
    void this.load(signal).then(page => {
      if (signal.aborted) return;
      const next = localPresence(page, performance.now());
      for (const key of next.keys()) if (!this.contacts.has(key)) next.delete(key);
      this.replace(next);
    }).catch(() => {
      if (!signal.aborted) this.replace(new Map());
    }).finally(() => {
      if (signal.aborted) return;
      this.request = undefined;
      if (this.again) {
        this.again = false;
        this.refresh();
      }
    });
  }
}
