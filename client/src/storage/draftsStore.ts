import type { Chat, ChatList } from '../api/chat'
import type { Anchor } from '../features/thread/geometry'
import type { Draft } from '../sync/mentions'
import { identifier, validList } from '../sync/validList.ts'
import { bindingOf, type Driver } from './manager.ts'
import type { Database } from './repository'
import type { Owner } from './types'

type Membership = Pick<Chat, 'chat_id' | 'membership_id'>
export type SavedDraft = Draft & { replyId?: string }
export interface DraftStore {
  bind(owner: Owner | null): Promise<void>
  reconcile(owner: Owner, list: ChatList): Promise<void>
  read(owner: Owner, chat: Membership): Promise<SavedDraft | undefined | 'unavailable'>
  save(owner: Owner, chat: Membership, draft?: SavedDraft): Promise<boolean>
  position(owner: Owner, chat: Membership): Promise<Anchor | undefined>
  move(owner: Owner, chat: Membership, anchor?: Anchor): Promise<void>
}

async function initialize(db: Database, owner: string) {
  await db.withTransactionAsync(async () => {
    const version = (await db.getFirstAsync<{ user_version: number }>('PRAGMA user_version'))?.user_version
    if (version === 0) {
      await db.execAsync(`
        CREATE TABLE owner (binding TEXT NOT NULL);
        CREATE TABLE entries (
          membership TEXT PRIMARY KEY NOT NULL, chat TEXT NOT NULL, draft TEXT, message TEXT, offset REAL
        );
        PRAGMA user_version=1;
      `)
      await db.runAsync('INSERT INTO owner VALUES(?)', owner)
    } else if (version !== 1) throw new Error('Unsupported draft schema')
    if ((await db.getFirstAsync<{ binding: string }>('SELECT binding FROM owner'))?.binding !== owner) {
      throw new Error('Draft owner mismatch')
    }
  })
}

function decode(source: string): SavedDraft {
  const { text, mentions, replyId } = JSON.parse(source) as SavedDraft
  if (typeof text !== 'string' || (replyId !== undefined && !identifier(replyId)) ||
    (mentions !== undefined && (!Array.isArray(mentions) || mentions.some(m =>
      !m || !identifier(m.account_id) || !Number.isInteger(m.start) || !Number.isInteger(m.end) ||
      m.start < 0 || m.start >= m.end || m.end > text.length)))) throw new Error('Invalid draft')
  return { text, mentions, replyId }
}

// This database has its own encryption key and lifecycle. A failed write must
// never destroy other conversations' drafts or trigger a history reset.
export function createDraftStore(driver: Driver): DraftStore {
  let bound: string | null | undefined
  let members: Map<string, string> | undefined
  let generation = 0
  let db: Database | undefined
  let tail = Promise.resolve()
  let blocked = false

  function enqueue<T>(job: () => Promise<T>) {
    const result = tail.then(job)
    tail = result.then(() => {}, () => {})
    return result
  }

  async function close() {
    try { await db?.closeAsync() } catch { /* Still invalidate the key. */ }
    db = undefined
  }

  async function purge() {
    blocked = true
    await close()
    try {
      await driver.purge()
      blocked = false
    } catch { /* Retry before the next authenticated list or logout. */ }
  }

  async function bind(owner: Owner | null) {
    const next = owner && bindingOf(owner)
    if (next === bound) {
      if (next) return
      await tail
      if (bound !== null || !blocked) return
    }
    const wipe = bound !== undefined || !next
    generation++
    bound = next
    members = undefined
    if (wipe) await enqueue(purge)
  }

  function access<T>(owner: Owner, chat: Membership | undefined, mode: 'list' | 'draft' | 'position',
    job: (db: Database) => Promise<T>): Promise<T | undefined> {
    const key = bindingOf(owner)
    const epoch = generation
    const allowed = () => epoch === generation && key === bound &&
      (!chat || (members ? members.get(chat.membership_id) === chat.chat_id : mode === 'position'))
    if (!allowed()) return Promise.resolve(undefined)
    return enqueue(async () => {
      if (!allowed()) return
      if (blocked && mode === 'list') await purge()
      if (blocked) return
      try {
        if (!db) {
          db = await driver.open(key, !!members)
          if (!db) return
          await initialize(db, key)
        }
        if (!allowed()) return
        const result = await job(db)
        if (allowed()) return result
      } catch {
        await close()
      }
    })
  }

  return {
    bind,
    async reconcile(owner, list) {
      if (bound !== bindingOf(owner) || !validList(list)) return
      const next = new Map(list.items.map(chat => [chat.membership_id, chat.chat_id]))
      members = next
      // Publish the in-memory fence before queuing the atomic disk removal.
      // No draft reads are allowed on a new launch until a list was verified.
      await access(owner, undefined, 'list', db => db.runAsync(`DELETE FROM entries WHERE
        (membership,chat) NOT IN (SELECT json_extract(value,'$[0]'), json_extract(value,'$[1]') FROM json_each(?))`,
      JSON.stringify([...next])))
    },
    async read(owner, chat) {
      const result = await access(owner, chat, 'draft', async db => {
        const row = await db.getFirstAsync<{ draft: string | null }>(
          'SELECT draft FROM entries WHERE membership=? AND chat=?', chat.membership_id, chat.chat_id)
        return row?.draft ? decode(row.draft) : null
      })
      return result === undefined ? 'unavailable' : result ?? undefined
    },
    async save(owner, chat, draft) {
      const saved = await access(owner, chat, 'draft', async db => {
        if (draft && (draft.text || draft.replyId)) {
          // Neither an attachment nor a resolved quote is a part of a draft.
          const payload = JSON.stringify(draft, ['text', 'mentions', 'account_id', 'start', 'end', 'replyId'])
          await db.runAsync(`INSERT INTO entries(membership,chat,draft) VALUES(?,?,?)
            ON CONFLICT(membership) DO UPDATE SET draft=excluded.draft WHERE chat=excluded.chat`,
          chat.membership_id, chat.chat_id, payload)
        } else {
          await db.runAsync('UPDATE entries SET draft=NULL WHERE membership=? AND chat=?', chat.membership_id, chat.chat_id)
        }
        return true
      })
      return saved === true
    },
    position(owner, chat) {
      // A cold read-only launch may read just this column for an eligible chat.
      return access(owner, chat, 'position', async db => {
        const row = await db.getFirstAsync<Anchor>(
          'SELECT message AS id,offset FROM entries WHERE membership=? AND chat=?', chat.membership_id, chat.chat_id)
        if (row && identifier(row.id) && Number.isFinite(row.offset)) return { id: row.id, offset: row.offset }
      })
    },
    async move(owner, chat, anchor) {
      await access(owner, chat, 'position', async db => {
        if (anchor) {
          await db.runAsync(`INSERT INTO entries(membership,chat,message,offset) VALUES(?,?,?,?)
            ON CONFLICT(membership) DO UPDATE SET message=excluded.message, offset=excluded.offset WHERE chat=excluded.chat`,
          chat.membership_id, chat.chat_id, anchor.id, anchor.offset)
        } else {
          await db.runAsync('UPDATE entries SET message=NULL,offset=NULL WHERE membership=? AND chat=?',
            chat.membership_id, chat.chat_id)
        }
      })
    },
  }
}
