import type { Chat, ChatList, History } from '../api/chat'
import type { Session } from '../api/transport/http'
import type { Anchor } from '../features/thread/geometry'
import { CACHE_TTL, type ChatCache, type ListSnapshot, type Owner, type SavedHistory } from '../storage/types.ts'
import { ApiError } from '../api/transport/http.ts'
import { restorePosition } from './drafts.ts'

export type Clock = { wall(): number; elapsed(): number }

export function caughtUp(history: History | undefined, chat: Chat, hint?: string) {
  return history?.membership_id === chat.membership_id && history.snapshot_seq === chat.last_event_seq &&
    (!hint || BigInt(hint) <= BigInt(history.snapshot_seq))
}

export function readableHistory(saved: SavedHistory | undefined, chat: Chat, checked: number, now: number) {
  if (!saved || chat.hidden || saved.history.membership_id !== chat.membership_id ||
      BigInt(saved.history.snapshot_seq) > BigInt(chat.last_event_seq)) return
  const first = Math.min(checked, saved.checkedAt)
  if (first > 0 && now >= Math.max(checked, saved.checkedAt) && now < first + CACHE_TTL) return saved
}

// Retain the earliest deadline. A process-local monotonic instant cannot be
// compared to one from an earlier boot. SQLite checks the persisted high water.
export class AccessTime {
  private wall: number
  private start: number
  private high: number
  private readonly clock: Clock
  constructor(clock: Clock) {
    this.clock = clock
    this.wall = this.high = clock.wall()
    this.start = clock.elapsed()
  }

  now() {
    const wall = this.clock.wall()
    const elapsed = this.clock.elapsed() - this.start
    if (!Number.isSafeInteger(wall) || wall < this.high || !Number.isFinite(elapsed) || elapsed < 0) return Infinity
    this.high = wall
    return Math.max(wall, this.wall + Math.floor(elapsed))
  }
}

export type LiveCache = {
  owner: Owner
  initial: ChatList
  droppedChatId?: string
  selected?: Chat
  positions: Map<string, Anchor>
  checkedAt: number
  confirmList(list: ChatList, checkedAt: number): void
  watchHistory(checkedAt?: number, chatId?: string): void
  now(): number
}

type Local = {
  kind: 'local'
  snapshot: ListSnapshot
  owner: Owner
  selected?: Chat
  droppedChatId?: string
  saved?: SavedHistory
  loading?: boolean
}
type Failure = 'urlMissing' | 'secureStorage' | 'iosConnection'
export type AccessState = (
  | Local
  | { kind: 'login' } | { kind: 'expired' } | { kind: 'checking' }
  | { kind: 'error'; error: Failure }
  | { kind: 'live'; boot: LiveCache }
) & { refreshing?: boolean }

type Backend = {
  current(): Session | null
  subscribe(listener: (session: Session | null) => void): () => void
  restore(): Promise<Session | null>
  forgetUnrestoredSession(): Promise<void>
}
type Sources = {
  api: Backend
  origin(): string
  savedOwner(): Promise<Owner | null>
  getList: (session: string, signal: AbortSignal) => Promise<ChatList>
  cache: ChatCache
  position?(owner: Owner, chat: Chat): Promise<Anchor | undefined>
  clock: Clock
}

function matches(owner: Owner, session: Session) {
  return owner.accountId === session.profile.account_id && owner.sessionId === session.session_id
}

// The disk reader never installs a fake session. Only an authenticated full
// list can mount side-effectful routes, even if refresh already succeeded.
export function createAccess({ api, origin, savedOwner, getList, cache, position, clock }: Sources) {
  let state: AccessState = { kind: 'checking' }
  let time = new AccessTime(clock)
  let request: AbortController | undefined
  let visit = 0
  let epoch = 0
  let active = true
  let needsKeychain = false
  let retry: ReturnType<typeof setTimeout> | undefined
  let deadline: ReturnType<typeof setTimeout> | undefined
  let watching: number | undefined
  // Expo can retain the route even while the gate hides an expired snapshot.
  // Remember only the id to dismiss, never its title, messages or permissions.
  let route: string | undefined
  let positions = new Map<string, Anchor>()
  const listeners = new Set<() => void>()

  function set(value: AccessState) {
    state = value
    for (const listener of listeners) listener()
  }

  function cancel() {
    epoch++
    visit++
    request?.abort()
    request = undefined
    clearTimeout(deadline)
    clearTimeout(retry)
    watching = undefined
    route = undefined
    positions = new Map()
  }

  function signOut() {
    cancel()
    set({ kind: 'login' })
  }

  function check(checkpoint = false) {
    clearTimeout(deadline)
    if (state.kind !== 'live' && state.kind !== 'local') return
    const owner = state.kind === 'live' ? state.boot.owner : state.owner
    const checked = state.kind === 'live' ? state.boot.checkedAt : state.snapshot.checkedAt
    const now = time.now()
    const history = state.kind === 'live' ? watching : state.saved?.checkedAt
    if (!checked || now < checked || now >= checked + CACHE_TTL) {
      void cache.checkpoint(owner, clock.wall(), true)
      const pending = !!request
      set({ kind: 'expired', refreshing: pending })
      if (!pending && active) void connect()
      return
    }
    let next = checked + CACHE_TTL
    let high = clock.wall()
    if (history !== undefined) {
      if (!history || history > now || now >= history + CACHE_TTL) {
        // If only monotonic time reached the deadline, a cold launch must
        // still notice that the wall clock is behind.
        if (history && now >= history + CACHE_TTL) high = Math.max(high, history + CACHE_TTL)
        if (state.kind === 'live') {
          // A newer list cannot indefinitely extend the life of a stale thread.
          // Unmount its navigation stack, including any sheets or viewers.
          const { boot } = state
          watching = undefined
          set({ kind: 'local', snapshot: { list: { items: boot.initial.items }, checkedAt: checked },
            owner, droppedChatId: route })
          if (active) void connect()
        } else set({ ...state, saved: undefined })
      } else next = Math.min(next, history + CACHE_TTL)
    }
    if (checkpoint) void cache.checkpoint(owner, high)
    if (active) deadline = setTimeout(() => check(true), Math.max(1, next - now))
  }

  function live(owner: Owner, list: ChatList, checkedAt: number) {
    const chat = state.kind === 'local' ? state.selected : undefined
    const selected = chat && list.items.find(c => !c.hidden && c.chat_id === chat.chat_id &&
      c.membership_id === chat.membership_id)
    if (!selected) positions.clear()
    const boot: LiveCache = {
      owner, initial: list, checkedAt, selected, droppedChatId: selected ? undefined : route,
      positions, now: () => time.now(),
      confirmList(list, at) {
        if (state.kind !== 'live' || state.boot !== boot) return
        boot.initial = list
        boot.checkedAt = at
        check()
      },
      watchHistory(at, chatId) {
        if (state.kind !== 'live' || state.boot !== boot) return
        watching = at
        route = chatId
        check()
      },
    }
    set({ kind: 'live', boot })
    check()
  }

  async function connect() {
    if (request || !active || state.kind === 'live') return
    clearTimeout(retry)
    const controller = new AbortController()
    request = controller
    const valid = () => controller === request && !controller.signal.aborted
    set({ ...state, refreshing: true })
    try {
      const session = api.current() ?? await api.restore()
      if (!valid()) return
      if (!session) return signOut()
      if (!active) return
      const owner = { origin: origin(), sessionId: session.session_id, accountId: session.profile.account_id }
      if (state.kind === 'local' && !matches(state.owner, session)) {
        positions.clear()
        set({ kind: 'checking', refreshing: true })
      }
      const checkedAt = clock.wall()
      const started = new AccessTime(clock)
      const list = await getList(session.session_id, controller.signal)
      if (!valid() || !api.current() || !matches(owner, api.current()!)) return
      // An authoritative result wins over any pending local read.
      epoch++
      visit++
      const completed = started.now()
      if (!Number.isSafeInteger(checkedAt) || checkedAt <= 0 || completed < checkedAt || completed >= checkedAt + CACHE_TTL) {
        void cache.checkpoint(owner, clock.wall(), true)
        set({ kind: 'expired', refreshing: false })
        if (active) retry = setTimeout(connect, 5000)
        return
      }
      time = started
      void cache.saveList(owner, list, checkedAt, new Map())
      live(owner, list, checkedAt)
    } catch (reason) {
      if (!valid()) return
      const code = reason instanceof ApiError && reason.code
      const error = code === 'api_url_missing' ? 'urlMissing' :
        code === 'secure_storage_failed' ? 'secureStorage' : 'iosConnection'
      if (state.kind === 'local' || state.kind === 'expired') set({ ...state, refreshing: false })
      else set({ kind: 'error', error })
      if (active && error !== 'urlMissing') retry = setTimeout(connect, 5000)
    } finally {
      if (valid()) request = undefined
    }
  }

  async function start() {
    const id = epoch
    try {
      const owner = await savedOwner()
      if (id !== epoch) return
      needsKeychain = false
      if (owner) {
        void cache.restore(owner, clock.wall()).then(snapshot => {
          if (epoch !== id || !snapshot || (api.current() && !matches(owner, api.current()!))) return
          if (snapshot === 'expired') set({ kind: 'expired', refreshing: !!request })
          else {
            set({ kind: 'local', snapshot, owner, refreshing: !!request })
            check()
          }
        })
      }
      await connect()
    } catch {
      if (epoch === id) {
        needsKeychain = true
        set({ kind: 'error', error: 'secureStorage' })
      }
    }
  }

  function retryAccess() {
    if (!active || request) return
    if (needsKeychain) {
      needsKeychain = false
      set({ kind: 'checking' })
      return start()
    }
    return connect()
  }

  return {
    snapshot: () => state,
    subscribe(listener: () => void) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    get positions() { return positions },
    mount() {
      const stop = api.subscribe(session => {
        if (!session) signOut()
        else if (state.kind === 'login') {
          set({ kind: 'checking' })
          void connect()
        }
      })
      void start()
      return () => { stop(); cancel() }
    },
    check,
    resume(foreground: boolean) {
      active = foreground
      check(true)
      if (!active) clearTimeout(retry)
      else if (state.kind !== 'login' && state.kind !== 'live') void retryAccess()
    },
    retry: retryAccess,
    cleared(snapshot: ListSnapshot) {
      // A late sheet callback must not remove a newer validated session.
      if (state.kind !== 'local' || state.snapshot !== snapshot) return
      const previous = state.selected?.chat_id
      cancel()
      route = previous
      set({ kind: 'checking' })
      if (active) void connect()
    },
    async forget(expected: AccessState = state) {
      // The confirmation may outlive its snapshot or a successful retry.
      if (api.current() || expected.kind !== state.kind ||
          (expected.kind === 'local' && (state.kind !== 'local' || expected.snapshot !== state.snapshot))) return
      cancel()
      set({ kind: 'checking' })
      try {
        await api.forgetUnrestoredSession()
        signOut()
      } catch {
        if (api.current()) void connect()
        else set({ kind: 'error', error: 'secureStorage' })
      }
    },
    async select(chat?: Chat) {
      check(true)
      if (state.kind !== 'local') return
      if (chat) {
        const requested = chat
        chat = state.snapshot.list.items.find(row => !row.hidden && row.chat_id === requested.chat_id &&
          row.membership_id === requested.membership_id)
        if (!chat) return
      }
      const id = ++visit
      const owner = state.owner
      route = chat?.chat_id
      set({ ...state, selected: chat, droppedChatId: undefined, saved: undefined, loading: !!chat })
      if (!chat) return
      const [saved, anchor] = await Promise.all([cache.read(owner, chat), position?.(owner, chat)])
      check()
      if (state.kind !== 'local' || id !== visit) return
      const visible = readableHistory(saved, chat, state.snapshot.checkedAt, time.now())
      if (visible) restorePosition(positions, chat, visible.history, owner.accountId, anchor)
      set({ ...state, saved: visible, loading: false })
      check()
    },
  }
}
