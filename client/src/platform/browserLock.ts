// Browsers without Web Locks use an atomic IndexedDB lease. The expiry also
// releases it if the tab is killed while a refresh is in flight.
async function withLease<T>(key: string, action: () => Promise<T>): Promise<T> {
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

export function browserLock<T>(key: string, action: () => Promise<T>) {
  return navigator.locks ? navigator.locks.request(key, action) : withLease(key, action)
}
