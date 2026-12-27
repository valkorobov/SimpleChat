import { ApiError, type Credentials, type StoredSession } from '../api/transport/http.ts'
import { iosOrigin } from './origin.ts'
import type { Owner } from '../storage/types'

type Keychain = {
  load(): Promise<string | null>
  save(value: string): Promise<void>
  clearPreviews?(): void
  clearCalls?(): void
  bindCache?(owner: Owner | null): Promise<void>
}

export function cacheOwner(origin: string | undefined, session: StoredSession | null): Owner | null {
  return origin && session?.account_id && session.session_id && session.refresh_token
    ? { origin, accountId: session.account_id, sessionId: session.session_id } : null
}

// One Keychain record binds the refresh token and any pending rotation to
// their server. Signing out leaves just the address for the next login.
export function nativeSession(initial: string | undefined, keychain: Keychain) {
  let selected = initial
  let loaded = false
  let queue = Promise.resolve()

  function clearDeviceKeys(localOnly = false) {
    let failed = false
    for (const clear of [keychain.clearPreviews, keychain.clearCalls]) {
      try { clear?.() } catch { failed = true }
    }
    // When forgetting an unreachable server, the session may still receive
    // pushes. Don't acknowledge local removal while either key is usable.
    if (failed && localOnly) throw new ApiError(0, 'secure_storage_failed')
  }

  function exclusive<T>(action: () => Promise<T>) {
    const result = queue.then(action)
    queue = result.then(() => undefined, () => undefined)
    return result
  }

  async function read(): Promise<StoredSession> {
    let record: StoredSession & { origin?: string }
    try {
      record = JSON.parse(await keychain.load() ?? '{}')
      if (!record || typeof record !== 'object') throw new Error()
    } catch {
      throw new ApiError(0, 'secure_storage_failed')
    }
    const { origin, ...session } = record
    // Older builds had only the configured address. A manual selection must
    // never become the destination of a legacy token.
    const bound = origin === undefined ? initial : typeof origin === 'string' ? iosOrigin(origin) : undefined
    if (!loaded) {
      selected = bound
      loaded = true
    }
    if (selected !== bound) throw new ApiError(401, 'session_changed')
    if (!bound || !session.session_id || !session.refresh_token) clearDeviceKeys()
    // Queue the binding before any caller can read the cache. Keychain access
    // remains independent of database open time on a cold launch.
    void keychain.bindCache?.(cacheOwner(bound, session))
    return bound ? session : {}
  }

  async function persist(origin: string, session: StoredSession | null, localOnly = false) {
    if (!session) {
      await keychain.bindCache?.(null)
      clearDeviceKeys(localOnly)
    }
    try {
      await keychain.save(JSON.stringify({ ...session, origin }))
      if (session) void keychain.bindCache?.(cacheOwner(origin, session))
    } catch {
      throw new ApiError(0, 'secure_storage_failed')
    }
  }

  function origin() {
    if (!selected) throw new ApiError(0, 'api_url_missing')
    return selected
  }

  const credentials: Credentials = {
    client: 'ios', origin, read, exclusive,
    write: (session, options) => persist(origin(), session, options?.localOnly),
  }

  const server = {
    initial,
    current: () => selected,
    select(value: string) {
      return exclusive(async () => {
        const next = iosOrigin(value)
        if (!next) throw new ApiError(0, 'api_url_missing')
        const session = await read()
        if (session.session_id || session.refresh_token) throw new ApiError(401, 'session_changed')
        await persist(next, null)
        selected = next
        return next
      })
    },
  }
  return { credentials, server }
}
