// Only an exact first-level handle is meaningful. Never forward a return URL,
// credentials or a query string through the sign-in flow.
export function profilePath(path: string) {
  return /^\/@([a-zA-Z0-9_]{4,32})\/?$/.exec(path)?.[1].toLowerCase()
}

export function profileIntent(path: string, associatedOrigin?: string) {
  // The internal parameter that presents the card is never an entry point.
  if (/[?&]profile=|\/%40/i.test(path)) return '/'
  if (!path.includes('/@')) return path
  if (!associatedOrigin || !path.startsWith(associatedOrigin + '/@')) return '/'
  const name = profilePath(path.slice(associatedOrigin.length))
  return name ? '/@' + name : '/'
}
