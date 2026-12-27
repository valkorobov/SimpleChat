import { browserLock } from './browserLock';
import { discardPush, suspendPush } from './browserPush';
import type { Credentials, StoredSession } from '../api/transport/http';

const key = 'simplechat.session.v1';
export const server = undefined; // Only the native app offers server selection.

function read(): StoredSession {
  try {
    const record = JSON.parse(localStorage.getItem(key) ?? '{}');
    return { session_id: record.session_id, operation: record.operation };
  } catch {
    return {};
  }
}

export const credentials: Credentials = {
  client: 'web',
  origin: () => location.origin,
  read: async () => read(),
  async write(record) {
    if (!record || record.session_id !== read().session_id) {
      await discardPush(record?.session_id).catch(() => {});
    }
    // Whitelist metadata. Both web credentials are HttpOnly cookies.
    if (!record) localStorage.removeItem(key);
    else localStorage.setItem(key, JSON.stringify({
      session_id: record.session_id, operation: record.operation,
    }));
  },
  suspendNotifications: suspendPush,
  exclusive: action => browserLock(key, action),
  observe(callback) {
    const changed = (event: StorageEvent) => {
      if (event.key !== key && event.key !== null) return;
      const session = read().session_id;
      if (!session && event.oldValue) {
        try {
          const previous = JSON.parse(event.oldValue)?.session_id;
          if (previous) void discardPush(undefined, previous).catch(() => {});
        } catch { /* Ignore malformed storage events. */ }
      }
      callback(session);
    };
    window.addEventListener('storage', changed);
    return () => window.removeEventListener('storage', changed);
  },
};
