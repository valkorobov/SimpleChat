type Preference = {
  isReduceTransparencyEnabled(): Promise<boolean>
  addEventListener(event: 'reduceTransparencyChanged', change: (enabled: boolean) => void): { remove(): void }
}

// Start opaque. A change delivered while the initial query is pending takes precedence.
export function watchTransparency(info: Preference, setGlass: (enabled: boolean) => void) {
  let pending = true
  const subscription = info.addEventListener('reduceTransparencyChanged', reduced => {
    pending = false
    setGlass(!reduced)
  })
  void info.isReduceTransparencyEnabled().then(reduced => {
    if (pending) setGlass(!reduced)
  }, () => {
    if (pending) setGlass(false)
  })
  return () => {
    pending = false
    subscription.remove()
  }
}
