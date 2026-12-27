// Only the public identifier travels in a link. Don't decode return URLs,
// query parameters or fragments into registration data.
export function invitePath(path: string) {
  return /^\/invite\/([\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12})\/?$/i.exec(path)?.[1].toLowerCase()
}

export function invitation(url: string, origin?: string) {
  if (!origin || !origin.startsWith('https://') || !url.startsWith(origin + '/invite/')) return
  const id = invitePath(url.slice(origin.length))
  if (id) return { id, origin }
}

export type RegistrationLink = NonNullable<ReturnType<typeof invitation>>

// Expo handles the initial URL before the login gate mounts its navigator.
// Retain just the verified link until the form closes or a session opens.
let pending: RegistrationLink | undefined
const listeners = new Set<() => void>()

export const registrationLinks = {
  current: () => pending,
  subscribe(listener: () => void) {
    listeners.add(listener)
    return () => { listeners.delete(listener) }
  },
  set(link?: RegistrationLink) {
    if (pending === link) return
    pending = link
    for (const listener of listeners) listener()
  },
}
