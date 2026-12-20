import { useCallback, useLayoutEffect, useRef } from 'react'
import { AppState, Dimensions, Platform, type TextInstance, type ViewInstance } from 'react-native'

// Measure the text, not the whole FlatList cell (it can start with a date and a divider).
function latestVisible(view: ViewInstance, texts: Map<string, TextInstance>) {
  const box = view.getBoundingClientRect()
  const screen = Platform.OS === 'web' ? window.visualViewport : null
  const { height, width } = screen ?? Dimensions.get('window')
  const x = screen?.offsetLeft ?? 0
  const y = screen?.offsetTop ?? 0
  const top = Math.max(box.top, y)
  const bottom = Math.min(box.bottom, y + height)
  const left = Math.max(box.left, x)
  const right = Math.min(box.right, x + width)
  if (bottom <= top || right <= left) return

  let latest: string | undefined
  for (const [seq, node] of texts) {
    if (latest && BigInt(seq) <= BigInt(latest)) continue
    const rect = node.getBoundingClientRect()
    if (!rect.height || !rect.width || rect.left >= right || rect.right <= left) continue
    const visible = Math.min(bottom, rect.bottom) - Math.max(top, rect.top)
    // An oversized message cannot expose half of its own height.
    if (visible >= Math.min(rect.height, bottom - top) / 2) latest = seq
  }
  return latest
}

export function useReadPosition(active: boolean, onRead: (seq: string) => void) {
  const viewport = useRef<ViewInstance>(null)
  const texts = useRef(new Map<string, TextInstance>())
  const positioned = useRef(false)
  const notify = useRef(onRead)
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined)
  useLayoutEffect(() => { notify.current = onRead }, [onRead])

  const schedule = useCallback(() => {
    clearTimeout(timer.current)
    if (!active || !positioned.current) return
    timer.current = setTimeout(() => {
      if (!viewport.current) return
      if (Platform.OS === 'web') {
        if (document.visibilityState !== 'visible' || !document.hasFocus()) return
      } else if (AppState.currentState !== 'active') return
      const seq = latestVisible(viewport.current, texts.current)
      if (seq) notify.current(seq)
    }, 180)
  }, [active])

  const track = useCallback((seq: string, node: TextInstance | null) => {
    if (!node) texts.current.delete(seq)
    else {
      texts.current.set(seq, node)
      schedule()
    }
  }, [schedule])

  useLayoutEffect(() => {
    schedule()
    const subscription = AppState.addEventListener('change', schedule)
    if (Platform.OS === 'web') {
      document.addEventListener('visibilitychange', schedule)
      window.addEventListener('focus', schedule)
      window.visualViewport?.addEventListener('resize', schedule)
      window.visualViewport?.addEventListener('scroll', schedule)
    }
    return () => {
      clearTimeout(timer.current)
      subscription.remove()
      if (Platform.OS === 'web') {
        document.removeEventListener('visibilitychange', schedule)
        window.removeEventListener('focus', schedule)
        window.visualViewport?.removeEventListener('resize', schedule)
        window.visualViewport?.removeEventListener('scroll', schedule)
      }
    }
  }, [schedule])

  const ready = useCallback(() => {
    positioned.current = true
    schedule()
  }, [schedule])
  return { viewport, track, schedule, ready }
}
