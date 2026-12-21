import type { Credentials, StoredSession } from '../api/transport/http';

const key = 'simplechat.session.v1';
export const server = undefined; // Only the native app offers server selection.

// Browsers without Web Locks use an atomic IndexedDB lease. The expiry also
// releases it if the tab is killed while a refresh is in flight.
async function withLease<T>(action: () => Promise<T>): Promise<T> {
  const db = await new Promise<IDBDatabase>((resolve, reject) => {
    const open = indexedDB.open(key, 1);
    open.onupgradeneeded = () => open.result.createObjectStore('locks');
    open.onsuccess = () => resolve(open.result);
    open.onerror = () => reject(open.error);
  });
  const owner = crypto.randomUUID();
  const update = (release = false) => new Promise<boolean>((resolve, reject) => {
    const tx = db.transaction('locks', 'readwrite');
    const locks = tx.objectStore('locks');
    const existing = locks.get(key);
    let acquired = false;
    existing.onsuccess = () => {
      const row = existing.result;
      if (release) {
        if (row?.owner === owner) locks.delete(key);
      } else if (!row || row.until < Date.now()) {
        locks.put({owner, until: Date.now() + 60_000}, key);
        acquired = true;
      }
    };
    tx.oncomplete = () => resolve(acquired);
    tx.onabort = () => reject(tx.error);
  });
  try {
    while (!await update()) await new Promise(resolve => setTimeout(resolve, 120));
    try {
      return await action();
    } finally {
      await update(true);
    }
  } finally {
    db.close();
  }
}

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
    // Whitelist metadata. Both web credentials are HttpOnly cookies.
    if (!record) localStorage.removeItem(key);
    else localStorage.setItem(key, JSON.stringify({
      session_id: record.session_id, operation: record.operation,
    }));
  },
  exclusive: action => navigator.locks ? navigator.locks.request(key, action) : withLease(action),
  observe(callback) {
    const changed = (event: StorageEvent) => {
      if (event.key === key || event.key === null) callback(read().session_id);
    };
    window.addEventListener('storage', changed);
    return () => window.removeEventListener('storage', changed);
  },
};
