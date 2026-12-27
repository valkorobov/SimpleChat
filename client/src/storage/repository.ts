import type { Chat, ChatList, History, Message, Reply } from '../api/chat'
import { ReplyCache } from '../sync/replies.ts'
import { sequence, validList } from '../sync/validList.ts'
import { validHistory } from '../sync/validHistory.ts'
import { CACHE_TTL, type SavedHistory } from './types.ts'
import { mediaIndex, type MediaFiles } from './mediaIndex.ts'

// All SQL, including transactions, runs on one private, keyed connection. Another
// connection (e.g. withExclusiveTransactionAsync) would need its own cipher key.
type Value = string | number
export interface Database {
  execAsync(sql: string): Promise<void>
  runAsync(sql: string, ...args: Value[]): Promise<unknown>
  getFirstAsync<T>(sql: string, ...args: Value[]): Promise<T | null>
  getAllAsync<T>(sql: string, ...args: Value[]): Promise<T[]>
  withTransactionAsync(job: () => Promise<void>): Promise<void>
  closeAsync(): Promise<void>
}

const MESSAGE_LIMIT = 500
const HISTORY_BYTES = 100 * 1024 * 1024

// Never serialize the entire query cache or arbitrary server fields. In
// particular omit Security, capabilities, file grants and permission flags.
const profile = ['account_id', 'username', 'display_name']
const common = ['items', 'membership_id', 'chat_id', 'kind', 'created_at', 'message_id', 'sender_id',
  'text', 'created_seq', 'deleted_at', 'author', ...profile]
const listFields = [...common, 'title', 'description', 'peer', 'members_count', 'role', 'avatar_id', 'own_avatar_id',
  'archived', 'hidden', 'pinned_at', 'muted', 'blocked', 'blocked_by_me', 'last_message', 'unread_count',
  'last_event_seq', 'last_read_seq', 'read_receipts', 'after_seq', 'through_seq']
const historyFields = [...common, 'forward_headers', 'forwarded_from', 'author_display_name', 'snapshot_seq', 'has_more', 'updated_seq', 'edited_at', 'content_version',
  'client_message_id', 'caption', 'mentions', 'start', 'end', 'reactions', 'count', 'emoji_id', 'mine',
  'reply_to', 'sticker_id', 'attachment', 'asset_id', 'duration', 'has_preview', 'height', 'mime', 'name',
  'size', 'width', 'voice', 'waveform']

const validTime = (time: number) => Number.isSafeInteger(time) && time > 0

// A list tombstone may precede the event. Remove the payload immediately
// without inventing a version or moving the applied cursor past missed events.
function redact(history: History, chat: Chat): History {
  const last = chat.last_message
  function deletion(row: Message | Reply) {
    return ('deleted_at' in row && row.deleted_at) || (row.message_id === last?.message_id && last.deleted_at)
  }
  const items = history.items.map((row): Message => {
    const deleted_at = deletion(row)
    if (deleted_at) {
      const { chat_id, sender_id, kind, message_id, created_seq, updated_seq, content_version, client_message_id, created_at } = row
      return { chat_id, sender_id, kind, message_id, created_seq, updated_seq, content_version, client_message_id,
        created_at, deleted_at, text: '', can_edit: false, can_delete: false }
    }
    const quote = row.reply_to
    const deleted = quote && deletion(quote)
    const reply_to = quote && deleted ? {
      message_id: quote.message_id, created_seq: quote.created_seq, updated_seq: quote.updated_seq, deleted_at: deleted,
    } : quote
    return { ...row, reply_to, can_edit: false, can_delete: false }
  })
  return { ...history, items: new ReplyCache().resolve(items) }
}

type State = { listing: string | null; checked: number; high: number; locked: number }
type Window = { id: string; membership: string; cursor: string; checked: number; body: string }

export function repository(db: Database, byteLimit = HISTORY_BYTES, files?: MediaFiles, now = Date.now) {
  const media = mediaIndex(db, files, now)
  async function initialize(binding: string) {
    await db.withTransactionAsync(async () => {
      const version = (await db.getFirstAsync<{ user_version: number }>('PRAGMA user_version'))?.user_version
      if (version === 0) {
        await db.execAsync(`
          CREATE TABLE state (
            singleton INTEGER PRIMARY KEY CHECK (singleton=1), binding TEXT NOT NULL, listing TEXT,
            checked INTEGER NOT NULL DEFAULT 0, high INTEGER NOT NULL DEFAULT 0, locked INTEGER NOT NULL DEFAULT 1
          );
          CREATE TABLE histories (
            id TEXT PRIMARY KEY NOT NULL, membership TEXT NOT NULL, cursor TEXT NOT NULL,
            checked INTEGER NOT NULL, used INTEGER NOT NULL, body TEXT NOT NULL,
            bytes INTEGER GENERATED ALWAYS AS (length(CAST(body AS BLOB))) STORED
          );
          CREATE INDEX recent ON histories(used);
          PRAGMA user_version=1;
        `)
        await db.runAsync('INSERT INTO state(singleton,binding) VALUES(1,?)', binding)
      } else if (version !== 1 && version !== 2) throw new Error('Unsupported cache schema')
      const row = await db.getFirstAsync<{ binding: string }>('SELECT binding FROM state')
      if (row?.binding !== binding) throw new Error('Cache owner mismatch')
      if (version !== 2) await media.migrate()
    })
    await media.scan().catch(() => {})
  }

  async function state() {
    const row = await db.getFirstAsync<State>('SELECT listing, checked, high, locked FROM state')
    if (!row) throw new Error('Missing cache state')
    const list: ChatList = row.listing ? JSON.parse(row.listing) : { items: [] }
    if (!validList(list)) throw new Error('Invalid cached list')
    return { ...row, list }
  }

  async function checkpoint(now: number, lock = false) {
    if (!validTime(now)) return db.execAsync('UPDATE state SET locked=1')
    await db.runAsync(`UPDATE state SET locked=locked OR ? OR high < checked OR ? < high OR ? >= checked + ?,
      high=max(high,?)`, Number(lock), now, now, CACHE_TTL, now)
  }

  async function restore(now: number) {
    await checkpoint(now)
    // Keep an expired listing out of JS memory, even during cold launch.
    const meta = await db.getFirstAsync<Omit<State, 'listing'>>(
      'SELECT checked, high, locked FROM state WHERE listing IS NOT NULL')
    if (!meta) return
    const { checked, high, locked } = meta
    if (locked || !validTime(checked) || !validTime(high) || now < checked || now >= checked + CACHE_TTL) return 'expired' as const
    return { list: (await state()).list, checkedAt: checked }
  }

  async function dropHistory(chat: Pick<Chat, 'chat_id' | 'membership_id'>) {
    await db.runAsync('DELETE FROM histories WHERE id=? AND membership=?', chat.chat_id, chat.membership_id)
  }

  async function load(chat: Chat): Promise<SavedHistory | undefined> {
    const row = await db.getFirstAsync<Window>('SELECT * FROM histories WHERE id=? AND membership=?',
      chat.chat_id, chat.membership_id)
    if (!row) return
    try {
      const { forward_headers, ...page }: History & { forward_headers?: boolean } = JSON.parse(row.body)
      if (row.cursor === page.snapshot_seq && validHistory(page, chat) && page.items.length <= MESSAGE_LIMIT) {
        return { history: redact(page, chat), ...(forward_headers !== true ? { refreshHeaders: true } : {}),
          checkedAt: validTime(row.checked) ? row.checked : 0 }
      }
    } catch { /* Treat a damaged window like eviction; other chats are independent. */ }
    await dropHistory(chat)
  }

  async function read(chat: Chat) {
    const { list, locked } = await state()
    if (locked) return
    const current = list.items.find(item => item.chat_id === chat.chat_id)
    if (current?.membership_id !== chat.membership_id || current.hidden) return
    const saved = await load(current)
    if (saved) await db.runAsync('UPDATE histories SET used=(SELECT max(used)+1 FROM histories) WHERE id=?', chat.chat_id)
    return saved
  }

  async function saveList(list: ChatList, checkedAt: number, hints: ReadonlyMap<string, string>) {
    if (!validList(list) || !validTime(checkedAt)) return
    await db.withTransactionAsync(async () => {
      const before = await state()
      const previous = new Map(before.list.items.map(item => [item.membership_id, item]))
      const items = list.items.map(chat => {
        const last = chat.last_message
        const old = previous.get(chat.membership_id)
        if (!last || !old || old.chat_id !== chat.chat_id || BigInt(chat.last_event_seq) < BigInt(old.last_event_seq)) {
          return last?.deleted_at ? { ...chat, last_message: { ...last, text: '' } } : chat
        }
        const deletion = last.deleted_at || (last.message_id === old.last_message?.message_id && old.last_message.deleted_at)
        return deletion ? { ...chat, last_message: { ...last, text: '', deleted_at: deletion } } : chat
      })
      const current = new Map(items.map(item => [item.chat_id, item]))
      await media.reconcileList({ ...list, items })
      const verified: string[] = []
      const windows = await db.getAllAsync<Pick<Window, 'id' | 'membership' | 'cursor'>>('SELECT id,membership,cursor FROM histories')
      for (const row of windows) {
        const chat = current.get(row.id)
        const old = previous.get(row.membership)
        if (!chat || chat.membership_id !== row.membership || !sequence(row.cursor) ||
          BigInt(chat.last_event_seq) < BigInt(row.cursor) || (old && BigInt(chat.last_event_seq) < BigInt(old.last_event_seq))) {
          await db.runAsync('DELETE FROM histories WHERE id=?', row.id)
          continue
        }
        if (chat.last_message?.deleted_at && (old?.last_message?.message_id !== chat.last_message.message_id ||
          old.last_message.deleted_at !== chat.last_message.deleted_at)) {
          const saved = await load(chat)
          if (saved) await db.runAsync('UPDATE histories SET body=? WHERE id=?', JSON.stringify({ ...saved.history, forward_headers: !saved.refreshHeaders }, historyFields), row.id)
        }
        if (chat.last_event_seq === row.cursor && BigInt(hints.get(row.id) ?? '0') <= BigInt(row.cursor)) verified.push(row.id)
      }
      const reset = before.locked || checkedAt < before.checked
      if (reset) await db.execAsync('UPDATE histories SET checked=0')
      if (verified.length) await db.runAsync(`UPDATE histories SET checked=? WHERE id IN (SELECT value FROM json_each(?))`,
        checkedAt, JSON.stringify(verified))
      await db.runAsync('UPDATE state SET listing=?, checked=?, high=?, locked=0',
        JSON.stringify({ items, own_avatar_id: list.own_avatar_id }, listFields),
        checkedAt, reset ? checkedAt : Math.max(checkedAt, before.high))
    })
    await media.cleanup()
  }

  async function saveHistory(chat: Chat, page: History, checkedAt?: number) {
    if (!validHistory(page, chat)) return
    await db.withTransactionAsync(async () => {
      const { list, high, locked } = await state()
      if (locked) return
      const current = list.items.find(item => item.chat_id === chat.chat_id)
      // Even if membership survived a server rollback, a response started
      // against its old list must not resurrect the discarded timeline.
      if (current?.membership_id !== chat.membership_id || BigInt(chat.last_event_seq) > BigInt(current.last_event_seq)) return
      const old = await db.getFirstAsync<Pick<Window, 'cursor' | 'checked'>>(
        'SELECT cursor,checked FROM histories WHERE id=?', chat.chat_id)
      if (old && BigInt(page.snapshot_seq) < BigInt(old.cursor)) return
      const complete = checkedAt !== undefined && validTime(checkedAt) && BigInt(page.snapshot_seq) >= BigInt(current.last_event_seq)
      const checked = complete ? checkedAt : old?.checked ?? 0
      if (checked > high) await db.runAsync('UPDATE state SET high=?', checked)
      const history = redact({ ...page, items: page.items.slice(-MESSAGE_LIMIT),
        has_more: page.has_more || page.items.length > MESSAGE_LIMIT }, current)
      const last = current.last_message
      if (last && !last.deleted_at) {
        const message = history.items.find(row => row.message_id === last.message_id)
        if (message?.deleted_at || (message?.kind === 'text' && BigInt(message.updated_seq) > BigInt(current.last_event_seq))) {
          current.last_message = { ...last, text: message.deleted_at ? '' : message.text, deleted_at: message.deleted_at }
          await db.runAsync('UPDATE state SET listing=?', JSON.stringify(list, listFields))
        }
      }
      await media.reconcileHistory(chat.chat_id, history)
      await db.runAsync(`INSERT INTO histories(id,membership,cursor,checked,used,body)
        VALUES(?,?,?,?,(SELECT coalesce(max(used),0)+1 FROM histories),?)
        ON CONFLICT(id) DO UPDATE SET membership=excluded.membership, cursor=excluded.cursor,
          checked=excluded.checked, used=excluded.used, body=excluded.body`, chat.chat_id, chat.membership_id,
        history.snapshot_seq, checked, JSON.stringify({ ...history, forward_headers: true }, historyFields))
      // Evict entire least-recent windows. No cursor may survive without its rows.
      await db.runAsync(`DELETE FROM histories WHERE id IN (
        SELECT id FROM (SELECT id, sum(bytes) OVER (ORDER BY used DESC) AS total FROM histories) WHERE total > ?
      )`, byteLimit)
    })
    await media.cleanup()
  }

  return { initialize, checkpoint, restore, read, saveList, saveHistory, media,
    async dropHistory(chat: Chat) { await dropHistory(chat); await media.cleanup() } }
}
