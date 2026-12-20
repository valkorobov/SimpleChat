// Only the server can lift a restriction. Poll while this screen is visible
// so an approval is noticed even after a broken WebSocket or local clock skew.
export function factorRecheck(until?: string | null, now = Date.now()) {
  if (!until) return false
  const delay = Date.parse(until) - now
  return delay > 0 ? Math.min(delay + 100, 30_000) : 5_000
}
