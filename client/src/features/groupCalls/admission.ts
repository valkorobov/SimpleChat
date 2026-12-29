// Only an uninterrupted wait in the foreground may join automatically. A
// resumed card always needs an explicit confirmation, even after a cold start.
export function admissionGuard(restored: boolean) {
  let generation = 0
  let manual = restored
  return {
    interrupt() { manual = true; generation++ },
    request() { manual = false },
    mayAutoJoin() { return !manual },
    generation: () => generation,
    current: (epoch: number, active: boolean) => active && epoch === generation,
  }
}

// ActivityKit can rotate a token before the first registration completes.
// Send only the newest pending token. An ambiguous response may be retried
// with a higher version, even if the device's wall clock moved backwards.
export function admissionTokens(initialVersion: number, signal: AbortSignal,
  send: (token: string, version: number) => Promise<void>) {
  let version = initialVersion
  let latest: string | undefined
  let sent: string | undefined
  let running = false
  return async (token: string) => {
    latest = token
    if (running) return
    running = true
    try {
      while (!signal.aborted && latest !== sent) {
        const value: string = latest
        version = Math.max(version + 1, Date.now())
        try {
          await send(value, version)
          sent = value
        } catch {
          if (latest === value) return // Wait for a new token or foreground retry.
        }
      }
    } finally { running = false }
  }
}
