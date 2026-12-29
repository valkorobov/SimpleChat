// Keep the invite only in memory. Never pass its code through a return URL,
// a notification, router search parameters or account storage.
export type RoomLink = { origin: string; code: string }
export function roomLink(url: string, origin?: string, allowBrowserFallback = false): RoomLink | undefined {
  if (!origin?.startsWith('https://') || !url.startsWith(origin + '/')) return
  const path = url.slice(origin.length)
  const match = /^\/(call|guest-call)\/([a-f0-9]{64})\/?$/.exec(path)
  if (match && (allowBrowserFallback || match[1] === 'call')) return { origin, code: match[2] }
}

export function linkAddress(link: RoomLink, guest = false) {
  return link.origin + (guest ? '/guest-call/' : '/call/') + link.code
}

type Intent = RoomLink | { id: string } | import('./callActivityPath').ActivityRoute
let pending: Intent | undefined
const listeners = new Set<() => void>()
export const roomLinks = {
  current: () => pending,
  subscribe(listener: () => void) {
    listeners.add(listener)
    return () => { listeners.delete(listener) }
  },
  set(intent?: Intent) {
    if (pending === intent) return
    pending = intent
    for (const listener of listeners) listener()
  },
}
