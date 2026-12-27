import type { Chat, ChatList, History } from '../api/chat'
import type { ImageBytes } from '../api/transport/http'
import { bindingOf, type createCache } from './manager.ts'
import { identity, type MediaKey, type MediaPreferences, type Packs } from './mediaIndex.ts'
import type { Owner } from './types'

type Fetch = (signal: AbortSignal) => Promise<ImageBytes>
type Job = {
  key: MediaKey; controller: AbortController; users: number
  result: Promise<ImageBytes | undefined>
}

export function mediaController(store: Pick<ReturnType<typeof createCache>, 'media'>) {
  const jobs = new Map<string, Job>()
  const listeners = new Set<() => void>()
  let owner: string | null = null
  let revision = 0
  let cleared = false

  function invalidate() {
    revision++
    for (const listener of listeners) listener()
  }

  function cancel(matches: (key: MediaKey) => boolean) {
    for (const [id, job] of jobs) {
      if (!matches(job.key)) continue
      jobs.delete(id)
      job.controller.abort()
    }
  }

  async function loadOnce(user: Owner, key: MediaKey, signal: AbortSignal, network?: Fetch) {
    const existing = await store.media(user, index => index.read(key))
    if (signal.aborted) return
    if (existing || !network) return existing
    const image = await network(signal)
    if (signal.aborted) return
    await store.media(user, index => index.write(key, image, signal))
    if (!signal.aborted) return image
  }

  // A local reader must never join a network fetch. Among readers in the
  // same mode, keep the request alive until its last consumer disappears.
  async function load(user: Owner, key: MediaKey, signal: AbortSignal, network?: Fetch) {
    if (signal.aborted || owner !== bindingOf(user)) return
    const { slot, revision } = identity(key)
    const id = JSON.stringify([slot, revision, !!network])
    let job = jobs.get(id)
    if (!job) {
      const controller = new AbortController()
      const result = loadOnce(user, key, controller.signal, network).finally(() => {
        if (jobs.get(id)?.controller === controller) jobs.delete(id)
      })
      job = { key, users: 0, controller, result }
      jobs.set(id, job)
    }
    const active = job
    active.users++
    function release() {
      if (--active.users === 0 && jobs.get(id) === active) {
        jobs.delete(id)
        active.controller.abort()
      }
    }
    signal.addEventListener('abort', release, { once: true })
    try {
      const value = await active.result
      if (!signal.aborted && !active.controller.signal.aborted) return value
    } catch (error) {
      if (!signal.aborted && !active.controller.signal.aborted) throw error
    } finally {
      signal.removeEventListener('abort', release)
      if (!signal.aborted) release()
    }
  }

  return {
    load,
    bind(user: Owner | null) {
      const next = user && bindingOf(user)
      if (owner === next) return
      owner = next
      cleared = false
      cancel(() => true)
      invalidate()
    },
    needsList: () => cleared,
    list(user: Owner, list: ChatList) {
      if (owner !== bindingOf(user)) return
      cleared = false
      if (!jobs.size) return
      const members = new Map(list.items.map(chat => [chat.membership_id, chat]))
      cancel(key => {
        if (key.kind === 'sticker') return false
        if (key.kind === 'avatar' && !key.chatId) return key.avatarId !== list.own_avatar_id
        const current = members.get(key.membershipId)
        if (!current || current.chat_id !== key.chatId || current.hidden) return true
        return key.kind === 'avatar' ? key.avatarId !== current.avatar_id :
          current.last_message?.message_id === key.messageId && !!current.last_message.deleted_at
      })
    },
    history(user: Owner, chat: Chat, page?: History) {
      if (owner !== bindingOf(user)) return
      cancel(key => {
        if (key.kind === 'avatar' || key.kind === 'sticker' || key.membershipId !== chat.membership_id) return false
        const row = page?.items.find(row => row.message_id === key.messageId)
        return !page || (!!row && (!!row.deleted_at || row.attachment?.asset_id !== key.assetId))
      })
    },
    async versions(user: Owner, packs: Packs) {
      if (owner !== bindingOf(user)) return
      const versions = new Map(packs.flatMap(pack => pack.stickers.map(s => [s.sticker_id, pack.version] as const)))
      cancel(key => key.kind === 'sticker' && versions.has(key.stickerId) && key.version !== versions.get(key.stickerId))
      if (await store.media(user, index => index.versions(packs))) invalidate()
    },
    async has(user: Owner, key: MediaKey, signal?: AbortSignal) {
      if (signal?.aborted || owner !== bindingOf(user)) return false
      const present = await store.media(user, index => index.has(key))
      return !!present && !signal?.aborted && owner === bindingOf(user)
    },
    subscribe(listener: () => void) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    revision: () => revision,
    usage: (user: Owner) => store.media(user, index => index.usage()),
    async configure(user: Owner, settings: MediaPreferences) {
      const result = await store.media(user, index => index.configure(settings))
      if (result) invalidate()
      return result
    },
    async clear(user: Owner) {
      if (owner !== bindingOf(user)) return
      cleared = true
      cancel(() => true)
      const result = await store.media(user, index => index.clear())
      invalidate()
      return result
    },
  }
}
