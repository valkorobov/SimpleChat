// The server decides permissions. Only use this delay to schedule a new check,
// never to unlock an action when the device's own clock changes.
export function restrictionDelay(until: string | null, serverTime: string) {
  return until ? Math.max(0, Date.parse(until) - Date.parse(serverTime)) : 0
}

export function nextRestrictionCheck(until: (string | null)[], serverTime: string) {
  const active = until.map(time => restrictionDelay(time, serverTime)).filter(ms => ms > 0)
  return active.length ? Math.min(...active) : undefined
}
