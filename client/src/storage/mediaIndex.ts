import type { ImageBytes } from '../api/transport/http'
import type { ChatList, History } from '../api/chat'
import type { Database } from './repository'
import { CACHE_TTL } from './types.ts'

type Membership = { chatId: string; membershipId: string }
export type MediaKey =
  | (Membership & { kind: 'avatar'; avatarId: string })
  | (Membership & { kind: 'preview' | 'photo'; messageId: string; assetId: string })
  | { kind: 'sticker'; stickerId: string; version?: number }
export type Packs = { version: number; stickers: { sticker_id: string }[] }[]
export type MediaPreferences = { limit: number; days: number }
export type Usage = MediaPreferences & Record<MediaKey['kind'] | 'history', number>
export const MiB = 1024 ** 2
export const limits = [256, 512, 1024, 2048].map(n => n * MiB)
export const lifetimes = [7, 30, 90, 0]
const day = 86_400_000

type Sealed = { file: string; secret: string; bytes: number }
type Entry = Sealed & { mime: ImageBytes['mime']; revision: string; used: number }
export type MediaFiles = {
  list(): string[]
  size(file: string): number
  seal(data: ArrayBuffer): Promise<Sealed>
  open(entry: Sealed): Promise<ArrayBuffer>
  remove(file: string): void
  purge(): void
}

export function identity(key: MediaKey) {
  const membership = key.kind === 'sticker' ? '' : key.membershipId
  const chat = key.kind === 'sticker' ? '' : key.chatId
  const item = key.kind === 'sticker' ? key.stickerId : key.kind === 'avatar' ? '' : key.messageId
  const revision = key.kind === 'sticker' ? String(key.version ?? '') : key.kind === 'avatar' ? key.avatarId : key.assetId
  return { slot: JSON.stringify([key.kind, chat, membership, item]), chat, membership, item, revision }
}

// Only ciphertext with opaque random filenames lives outside SQLCipher. The
// trigger revokes the file key in the same commit as the message or membership.
export function mediaIndex(db: Database, files?: MediaFiles, now = Date.now) {
  async function migrate() {
    await db.execAsync(`
      CREATE TABLE media (
        slot TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, chat TEXT NOT NULL, membership TEXT NOT NULL,
        item TEXT NOT NULL, revision TEXT NOT NULL, file TEXT UNIQUE NOT NULL, secret TEXT NOT NULL,
        mime TEXT NOT NULL, bytes INTEGER NOT NULL, used INTEGER NOT NULL
      );
      CREATE INDEX media_history ON media(chat, membership);
      CREATE INDEX media_usage ON media(used);
      CREATE TABLE pending_removals (file TEXT PRIMARY KEY NOT NULL);
      CREATE TRIGGER remove_media AFTER DELETE ON media BEGIN
        INSERT OR IGNORE INTO pending_removals(file) VALUES (old.file);
      END;
      CREATE TRIGGER remove_attachments AFTER DELETE ON histories BEGIN
        DELETE FROM media WHERE chat=old.id AND membership=old.membership AND kind IN ('preview','photo');
      END;
      CREATE TABLE media_preferences (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), capacity INTEGER NOT NULL, days INTEGER NOT NULL
      );
      INSERT INTO media_preferences VALUES (1,1073741824,30);
      PRAGMA user_version=2;
    `)
  }

  async function preferences(): Promise<MediaPreferences> {
    const row = await db.getFirstAsync<MediaPreferences>('SELECT capacity AS "limit", days FROM media_preferences')
    if (!row) throw new Error('Missing media preferences')
    return row
  }

  async function prune({ days, limit }: MediaPreferences) {
    if (days) await db.runAsync('DELETE FROM media WHERE used<=?', now() - days * day)
    if (!await db.getFirstAsync('SELECT sum(bytes) FROM media HAVING sum(bytes)>?', limit)) return
    await db.runAsync(`DELETE FROM media WHERE slot IN (
      SELECT slot FROM (SELECT slot, sum(bytes) OVER (ORDER BY used DESC, rowid DESC) AS total FROM media) WHERE total>?
    )`, limit)
  }

  async function cleanup() {
    if (!files) return
    const removed: string[] = []
    for (const { file } of await db.getAllAsync<{ file: string }>('SELECT file FROM pending_removals')) {
      try { files.remove(file); removed.push(file) } catch { /* Retry after the next commit or launch. */ }
    }
    if (removed.length) await db.runAsync('DELETE FROM pending_removals WHERE file IN (SELECT value FROM json_each(?))',
      JSON.stringify(removed))
  }

  // Also catch a process kill between writing the ciphertext and indexing it,
  // and files evicted independently by iOS from Library/Caches.
  async function scan(verifySizes = false) {
    if (!files) return
    const physical = new Set(files.list())
    const missing: string[] = []
    // On cold launch listing the directory is enough. Stat individual files
    // only when opening them or when the user asks for an exact size report.
    for (const { file, bytes } of await db.getAllAsync<Pick<Sealed, 'file' | 'bytes'>>('SELECT file,bytes FROM media')) {
      if (!physical.delete(file) || (verifySizes && files.size(file) !== bytes)) missing.push(file)
    }
    await db.withTransactionAsync(async () => {
      if (missing.length) await db.runAsync('DELETE FROM media WHERE file IN (SELECT value FROM json_each(?))',
        JSON.stringify(missing))
      if (physical.size) await db.runAsync('INSERT OR IGNORE INTO pending_removals SELECT value FROM json_each(?)',
        JSON.stringify([...physical]))
      await prune(await preferences())
    })
    await cleanup()
  }

  async function reconcileList(list: ChatList) {
    const allowed = list.items.filter(chat => !chat.hidden)
      .map(chat => [chat.chat_id, chat.membership_id, chat.avatar_id ?? '', chat.last_message?.deleted_at ? chat.last_message.message_id : ''])
    allowed.push(['', '', list.own_avatar_id ?? '', ''])
    // Reuse a single materialized set across all cached files.
    await db.runAsync(`WITH current AS MATERIALIZED (
      SELECT value->>0 AS id, value->>1 AS member, value->>2 AS avatar, value->>3 AS deleted FROM json_each(?)
    ) DELETE FROM media WHERE kind!='sticker' AND (
      (chat,membership) NOT IN (SELECT id,member FROM current) OR
      (kind='avatar' AND (chat,membership,revision) NOT IN (SELECT id,member,avatar FROM current)) OR
      (kind!='avatar' AND (chat,membership,item) IN (SELECT id,member,deleted FROM current WHERE deleted!=''))
    )`, JSON.stringify(allowed))
    const { days } = await preferences()
    if (days) await db.runAsync('DELETE FROM media WHERE used<=?', now() - days * day)
  }

  async function reconcileHistory(chat: string, page: History) {
    const assets = page.items.flatMap(row => !row.deleted_at && row.attachment ? [[row.message_id, row.attachment.asset_id]] : [])
    await db.runAsync(`DELETE FROM media WHERE chat=? AND membership=? AND kind IN ('preview','photo')
      AND (item,revision) NOT IN (SELECT value->>0,value->>1 FROM json_each(?))`,
    chat, page.membership_id, JSON.stringify(assets))
  }

  async function versions(packs: Packs) {
    const known = packs.flatMap(pack => pack.stickers.map(sticker => [sticker.sticker_id, String(pack.version)]))
    await db.runAsync(`DELETE FROM media WHERE kind='sticker' AND EXISTS (
      SELECT 1 FROM json_each(?) WHERE value->>0=item AND value->>1!=revision)`, JSON.stringify(known))
    const changed = await db.getFirstAsync<{ count: number }>('SELECT changes() AS count')
    await cleanup()
    return !!changed?.count
  }

  async function allowed(key: MediaKey) {
    const at = now()
    const { chat, membership, item, revision } = identity(key)
    const valid = await db.getFirstAsync<{ own: string | null }>(`
      SELECT listing->>'own_avatar_id' AS own FROM state
      WHERE locked=0 AND listing IS NOT NULL AND checked>0 AND high<=? AND checked+?>?
      AND (?='' OR EXISTS (
        SELECT 1 FROM json_each(listing,'$.items')
        WHERE value->>'chat_id'=? AND value->>'membership_id'=? AND value->>'hidden'=0
          AND (?!='avatar' OR value->>'avatar_id'=?)
      ))`, at, CACHE_TTL, at, chat, chat, membership, key.kind, revision)
    if (!valid) return false
    if (key.kind === 'sticker') return !!item
    if (key.kind === 'avatar') return !!revision && (chat ? !!membership : !membership && valid.own === revision)
    if (!chat || !membership || !item || !revision) return false
    return !!await db.getFirstAsync(`SELECT 1 FROM histories, json_each(body,'$.items')
      WHERE histories.id=? AND membership=? AND checked>0 AND checked<=? AND checked+?>?
      AND value->>'message_id'=? AND value->>'deleted_at' IS NULL
      AND value->>'$.attachment.asset_id'=? AND (?!='photo' OR value->>'kind'='photo') LIMIT 1`,
    chat, membership, at, CACHE_TTL, at, item, revision, key.kind)
  }

  async function find(key: MediaKey) {
    if (!files) return
    const { slot, revision } = identity(key)
    const row = await db.getFirstAsync<Entry>('SELECT * FROM media WHERE slot=?', slot)
    if (!row || (revision && row.revision !== revision)) return
    const { days } = await preferences()
    if ((days && row.used <= now() - days * day) || files.size(row.file) !== row.bytes) {
      await forget(row.file)
      return
    }
    if (await allowed(key)) return row
  }

  async function forget(file: string) {
    await db.runAsync('DELETE FROM media WHERE file=?', file)
    await cleanup()
  }

  async function read(key: MediaKey): Promise<ImageBytes | undefined> {
    const row = await find(key)
    if (!row || !files) return
    try {
      const data = await files.open(row)
      if (!await allowed(key)) return
      await db.runAsync('UPDATE media SET used=? WHERE file=?', now(), row.file)
      return { data, mime: row.mime }
    } catch { await forget(row.file) }
  }

  async function write(key: MediaKey, image: ImageBytes, signal: AbortSignal) {
    const { slot, chat, membership, item, revision } = identity(key)
    if (!files || !revision || signal.aborted || !await allowed(key)) return
    const settings = await preferences()
    if (!image.data.byteLength || image.data.byteLength > settings.limit) return
    const sealed = await files.seal(image.data)
    let published = false
    try {
      if (signal.aborted || !await allowed(key)) return
      await db.withTransactionAsync(async () => {
        if (signal.aborted) throw new Error('Cancelled media write')
        await db.runAsync('DELETE FROM media WHERE slot=?', slot)
        await db.runAsync('INSERT INTO media VALUES (?,?,?,?,?,?,?,?,?,?,?)',
          slot, key.kind, chat, membership, item, revision, sealed.file, sealed.secret, image.mime, sealed.bytes, now())
        await prune(settings)
      })
      published = true
    } finally {
      if (!published) files.remove(sealed.file)
    }
    await cleanup()
  }

  async function usage(): Promise<Usage> {
    await scan(true)
    const result = { ...await preferences(), history: 0, avatar: 0, sticker: 0, preview: 0, photo: 0 }
    const size = await db.getFirstAsync<{ total: number }>(`SELECT coalesce(length(CAST(listing AS BLOB)),0)
      + coalesce((SELECT sum(bytes) FROM histories),0) AS total FROM state`)
    result.history = size?.total ?? 0
    const rows = await db.getAllAsync<{ kind: MediaKey['kind']; total: number }>('SELECT kind,sum(bytes) AS total FROM media GROUP BY kind')
    for (const row of rows) result[row.kind] = row.total
    return result
  }

  async function configure(settings: MediaPreferences) {
    if (!limits.includes(settings.limit) || !lifetimes.includes(settings.days)) throw new Error('Invalid media preferences')
    await db.withTransactionAsync(async () => {
      await db.runAsync('UPDATE media_preferences SET capacity=?, days=?', settings.limit, settings.days)
      await prune(settings)
    })
    return usage()
  }

  async function clear() {
    await db.withTransactionAsync(async () => {
      await db.execAsync('DELETE FROM media; DELETE FROM histories; UPDATE state SET listing=NULL, checked=0, locked=1')
    })
    await cleanup()
    // Reclaim free SQLCipher pages after the removal has been committed.
    await db.execAsync('VACUUM')
    const result = await usage()
    if (await db.getFirstAsync('SELECT 1 FROM pending_removals LIMIT 1')) throw new Error('Pending media cleanup')
    return result
  }

  return { migrate, scan, cleanup, reconcileList, reconcileHistory, versions, read, write,
    has: async (key: MediaKey) => !!await find(key), configure, usage, clear }
}
