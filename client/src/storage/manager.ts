import { repository, type Database } from './repository.ts'
import type { ChatCache, Owner } from './types.ts'
import type { MediaFiles } from './mediaIndex.ts'

export interface Driver {
  open(binding: string, create: boolean): Promise<Database | undefined>
  purge(): Promise<void>
}

export function bindingOf(owner: Owner) {
  return JSON.stringify([owner.origin, owner.accountId, owner.sessionId])
}

// One queue owns all access to this connection, including opening, migrating,
// invalidating and deleting it. Rebinding fences queued work synchronously.
type MediaIndex = ReturnType<typeof repository>['media']

export function createCache(driver: Driver, files?: MediaFiles): ChatCache & {
  media<T>(owner: Owner, job: (index: MediaIndex) => Promise<T>): Promise<T | undefined>
} {
  let bound: string | null | undefined
  let epoch = 0
  let tail = Promise.resolve()
  let database: Database | undefined
  let store: ReturnType<typeof repository> | undefined
  let blocked = false

  function enqueue<T>(job: () => Promise<T>): Promise<T> {
    const result = tail.then(job)
    tail = result.then(() => {}, () => {})
    return result
  }

  async function close() {
    const db = database
    database = undefined
    store = undefined
    try { await db?.closeAsync() } catch { /* Still invalidate the key. */ }
  }

  async function purge() {
    blocked = true
    await close()
    try {
      try { await driver.purge() } finally { files?.purge() }
      blocked = false
    } catch { /* Retry cleanup before writing a fresh verified list. */ }
  }

  async function bind(owner: Owner | null) {
    const next = owner && bindingOf(owner)
    if (bound === next) {
      if (next) return
      // A fire-and-forget read of an empty Keychain may have scheduled this
      // wipe already. A concurrent logout still needs to wait for it.
      await tail
      if (bound !== null || !blocked) return
    }
    const reset = bound !== undefined || !next
    epoch++
    bound = next
    if (reset) await enqueue(purge)
  }

  async function access<T>(
    owner: Owner, operation: (repo: ReturnType<typeof repository>) => Promise<T>,
    mode: 'read' | 'write' | 'list' = 'write',
  ) {
    const binding = bindingOf(owner)
    if (binding !== bound) return
    const generation = epoch
    return enqueue(async () => {
      if (epoch !== generation) return
      if (blocked && mode === 'list') await purge()
      if (blocked) return
      try {
        if (!store) {
          database = await driver.open(binding, mode === 'list')
          if (!database) return
          const opened = repository(database, undefined, files)
          await opened.initialize(binding)
          store = opened
        }
        if (epoch !== generation) return
        const result = await operation(store)
        if (epoch === generation) return result
      } catch {
        // A locked Keychain can prevent opening the database. Leave it intact
        // for the next unlock. A failed write must never expose an old grant.
        if (mode === 'read' && !database) return
        await purge()
      }
    })
  }

  return {
    bind,
    // Media file errors must never purge the message database. All file and
    // index operations share its queue so a late download cannot undo a wipe.
    media: (owner, job) => access(owner, repo => job(repo.media).catch(() => undefined), 'read'),
    restore: (owner, now) => access(owner, repo => repo.restore(now), 'read'),
    checkpoint: (owner, now, lock) => access(owner, repo => repo.checkpoint(now, lock)),
    read: (owner, chat) => access(owner, repo => repo.read(chat), 'read'),
    saveList: (owner, list, checkedAt, hints) =>
      access(owner, repo => repo.saveList(list, checkedAt, hints), 'list'),
    saveHistory: (owner, chat, history, checkedAt) =>
      access(owner, repo => repo.saveHistory(chat, history, checkedAt)),
    dropHistory: (owner, chat) => access(owner, repo => repo.dropHistory(chat)),
  }
}

// Stock SQLite silently ignores the key pragma. Refuse to create any tables
// unless the native binary proves SQLCipher is present.
export async function unlock(db: Database, secret: string) {
  const cipher = await db.getFirstAsync<{ cipher_version: string }>('PRAGMA cipher_version')
  if (!cipher?.cipher_version || !/^[0-9a-f]{64}$/.test(secret)) throw new Error('Encrypted storage unavailable')
  await db.execAsync(`PRAGMA key = "x'${secret}'"`)
}
