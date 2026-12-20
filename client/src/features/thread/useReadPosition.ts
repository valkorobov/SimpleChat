import { useNavigation, type NativeStackNavigationProp } from 'expo-router'
import { useCallback, useLayoutEffect, useRef, type RefObject } from 'react'
import { AppState, Dimensions, Keyboard, Platform, type KeyboardEvent, type TextInstance, type ViewInstance } from 'react-native'
import { intersect, readable } from './geometry'
import { isIPad } from '../../platform/apple'

type Content = TextInstance | ViewInstance
type Footer = RefObject<ViewInstance | null>

function visibleArea(view: ViewInstance, footer?: Footer) {
  const visual = Platform.OS === 'web' ? window.visualViewport : null
  const { height, width } = visual ?? Dimensions.get('window')
  const left = visual?.offsetLeft ?? 0
  const top = visual?.offsetTop ?? 0
  // iPad keyboard frames are in display coordinates. The local viewport and
  // footer already account for the keyboard guide in the current window.
  const keyboard = Platform.OS === 'ios' && !isIPad ? Keyboard.metrics() : undefined
  const panel = footer?.current?.getBoundingClientRect()
  // The list starts after the measured header. Clip again while the keyboard and
  // footer are moving independently of the list and when the browser is zoomed.
  const bottom = Math.min(top + height, keyboard?.screenY || Infinity, panel?.height ? panel.top : Infinity)
  return intersect(view.getBoundingClientRect(), { left, top, right: left + width, bottom })
}

export function useReadPosition(active: boolean, onRead: (seq: string) => void, footer?: Footer) {
  const navigation = useNavigation<NativeStackNavigationProp<Record<string, object | undefined>>>()
  const viewport = useRef<ViewInstance>(null)
  const jump = useRef<ViewInstance>(null)
  const contents = useRef(new Map<string, Content>())
  const positioned = useRef(false)
  const transitioning = useRef(false)
  const keyboardUntil = useRef(0)
  const enabled = useRef(active)
  const notify = useRef(onRead)
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined)
  useLayoutEffect(() => { notify.current = onRead }, [onRead])

  const schedule = useCallback(() => {
    clearTimeout(timer.current)
    if (!enabled.current || !positioned.current || transitioning.current) return
    timer.current = setTimeout(() => {
      if (!enabled.current || !positioned.current || transitioning.current ||
        !navigation.isFocused() || !viewport.current) return
      if (Platform.OS === 'web') {
        if (document.visibilityState !== 'visible' || !document.hasFocus()) return
      } else if (AppState.currentState !== 'active') return
      const area = visibleArea(viewport.current, footer)
      const cover = jump.current?.getBoundingClientRect()
      let latest: string | undefined
      for (const [seq, node] of contents.current) {
        if (latest && BigInt(seq) <= BigInt(latest)) continue
        if (readable(node.getBoundingClientRect(), area, cover)) latest = seq
      }
      if (latest) notify.current(latest)
    }, 180 + Math.max(0, keyboardUntil.current - Date.now()))
  }, [navigation, footer])

  const track = useCallback((seq: string, node: Content | null) => {
    if (!node) contents.current.delete(seq)
    else {
      contents.current.set(seq, node)
      schedule()
    }
  }, [schedule])

  useLayoutEffect(() => {
    enabled.current = active
    schedule()
    return () => {
      enabled.current = false
      clearTimeout(timer.current)
    }
  }, [active, schedule])

  useLayoutEffect(() => {
    const start = () => {
      transitioning.current = true
      clearTimeout(timer.current)
    }
    const finish = () => {
      transitioning.current = false
      schedule()
    }
    // A native interactive pop can take much longer than the read delay, even
    // while the screen still has focus. A cancelled gesture keeps the same refs.
    const off = [
      navigation.addListener('transitionStart', start),
      navigation.addListener('transitionEnd', finish),
      navigation.addListener('gestureCancel', finish),
    ]
    const subscription = AppState.addEventListener('change', schedule)
    const moving = ({ duration }: KeyboardEvent) => {
      keyboardUntil.current = Date.now() + duration
      schedule()
    }
    const keyboard = Platform.OS === 'ios' ? [
      Keyboard.addListener('keyboardWillChangeFrame', moving),
      Keyboard.addListener('keyboardDidShow', schedule),
      Keyboard.addListener('keyboardDidHide', schedule),
    ] : []
    if (Platform.OS === 'web') {
      document.addEventListener('visibilitychange', schedule)
      window.addEventListener('focus', schedule)
      window.visualViewport?.addEventListener('resize', schedule)
      window.visualViewport?.addEventListener('scroll', schedule)
    }
    return () => {
      off.forEach(unsubscribe => unsubscribe())
      subscription.remove()
      keyboard.forEach(listener => listener.remove())
      if (Platform.OS === 'web') {
        document.removeEventListener('visibilitychange', schedule)
        window.removeEventListener('focus', schedule)
        window.visualViewport?.removeEventListener('resize', schedule)
        window.visualViewport?.removeEventListener('scroll', schedule)
      }
    }
  }, [navigation, schedule])

  const pause = useCallback(() => {
    positioned.current = false
    clearTimeout(timer.current)
  }, [])
  const ready = useCallback(() => {
    positioned.current = true
    schedule()
  }, [schedule])
  return { viewport, jump, track, schedule, pause, ready }
}
