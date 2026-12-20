export type Scheme = 'light' | 'dark'
export type Mode = Scheme | 'system'

export function resolveScheme(mode: Mode, system: Scheme | null): Scheme {
  return mode === 'system' ? system ?? 'light' : mode
}

// An explicit choice, even "system", wins over an older read from storage.
export function restoreMode(selected: Mode | undefined, stored: string | null): Mode {
  if (selected) return selected
  return stored === 'dark' || stored === 'light' ? stored : 'system'
}

type Update = (enabled: boolean) => void
type Event = 'reduceMotionChanged' | 'darkerSystemColorsChanged'
type NativeAccessibility = {
  addEventListener(event: Event, update: Update): { remove(): void }
  isReduceMotionEnabled(): Promise<boolean>
  isDarkerSystemColorsEnabled(): Promise<boolean>
}

export function watchNativeAccessibility(info: NativeAccessibility, motion: Update, contrast: Update) {
  let active = true
  function watch(event: Event, read: () => Promise<boolean>, update: Update) {
    // Listen first. An event supersedes only its own pending initial query.
    let pending = true
    const subscription = info.addEventListener(event, enabled => {
      pending = false
      if (active) update(enabled)
    })
    void read().then(enabled => {
      if (active && pending) update(enabled)
    }, () => { /* Keep the fallback and continue listening for changes. */ })
    return subscription
  }
  const movement = watch('reduceMotionChanged', () => info.isReduceMotionEnabled(), motion)
  const colors = watch('darkerSystemColorsChanged', () => info.isDarkerSystemColorsEnabled(), contrast)
  return () => {
    active = false
    movement.remove()
    colors.remove()
  }
}

type Media = Pick<MediaQueryList, 'matches' | 'addEventListener' | 'removeEventListener'>

export function watchWebAccessibility(match: (query: string) => Media, motion: Update, contrast: Update) {
  const reduced = match('(prefers-reduced-motion: reduce)')
  const stronger = match('(prefers-contrast: more)')
  const forced = match('(forced-colors: active)')
  const queries = [reduced, stronger, forced]
  function sync() {
    motion(reduced.matches)
    contrast(stronger.matches || forced.matches)
  }
  for (const media of queries) media.addEventListener('change', sync)
  sync()
  return () => {
    for (const media of queries) media.removeEventListener('change', sync)
  }
}
