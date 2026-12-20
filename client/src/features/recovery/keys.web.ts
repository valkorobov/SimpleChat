import { encode, type Pending } from './protocol'

type Stored = { request: Pending; key: CryptoKey }

// IndexedDB can persist a non-extractable CryptoKey without exporting its private bytes.
async function records<T>(write: boolean, query: (store: IDBObjectStore) => IDBRequest<T>): Promise<T> {
  const db = await new Promise<IDBDatabase>((resolve, reject) => {
    const open = indexedDB.open('simplechat.recovery.v1', 1)
    open.onupgradeneeded = () => open.result.createObjectStore('requests')
    open.onsuccess = () => resolve(open.result)
    open.onerror = () => reject(open.error)
  })
  try {
    return await new Promise<T>((resolve, reject) => {
      const tx = db.transaction('requests', write ? 'readwrite' : 'readonly')
      const result = query(tx.objectStore('requests'))
      tx.oncomplete = () => resolve(result.result)
      tx.onabort = () => reject(tx.error)
    })
  } finally { db.close() }
}

export async function generate() {
  const pair = await crypto.subtle.generateKey({ name: 'Ed25519' }, false, ['sign', 'verify']) as CryptoKeyPair
  const raw = await crypto.subtle.exportKey('raw', pair.publicKey)
  return {
    public_key: encode(new Uint8Array(raw)),
    async save(request: Pending) {
      await records(true, store => store.add({ request, key: pair.privateKey }, request.request_id))
    },
  }
}

export async function forget(id: string) {
  await records(true, store => store.delete(id))
}

export async function pending(): Promise<Pending[]> {
  const saved: Stored[] = await records(false, store => store.getAll())
  const active = []
  for (const { request } of saved) {
    if (Date.parse(request.expires_at) > Date.now()) active.push(request)
    else await forget(request.request_id)
  }
  return active
}

export async function sign(id: string, bytes: Uint8Array) {
  const row: Stored | undefined = await records(false, store => store.get(id))
  if (!row) throw new Error('missing_recovery_key')
  return new Uint8Array(await crypto.subtle.sign('Ed25519', row.key, new Uint8Array(bytes)))
}
