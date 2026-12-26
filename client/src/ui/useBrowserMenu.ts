import { useEffect, useLayoutEffect, useRef, type RefObject } from 'react'
import { Platform, type ViewInstance } from 'react-native'
import type { MenuAnchor } from './platformTypes'

// Keep the DOM trigger as well as the pointer position. A keyboard invocation
// has no reliable mouse coordinates, and a row can move when the window resizes.
export function useBrowserMenu(ref: RefObject<ViewInstance | null>, enabled: boolean, open: (anchor: MenuAnchor) => void) {
  const action = useRef(open)
  useLayoutEffect(() => { action.current = open })
  useEffect(() => {
    if (Platform.OS !== 'web' || !enabled || !ref.current) return
    const element = ref.current as unknown as HTMLElement
    function context(event: MouseEvent) {
      if (event.target instanceof Element && event.target.closest('a[href]')) return
      event.preventDefault()
      const rect = element.getBoundingClientRect()
      const point = event.clientX || event.clientY
        ? { x: event.clientX - rect.left, y: event.clientY - rect.top } : undefined
      action.current({ element, point })
    }
    function keyboard(event: KeyboardEvent) {
      if (event.key !== 'ContextMenu' && !(event.key === 'F10' && event.shiftKey)) return
      if (event.target instanceof Element && event.target.closest('a[href]')) return
      event.preventDefault()
      if (!event.repeat) action.current({ element: event.target instanceof HTMLElement ? event.target : element })
    }
    element.addEventListener('contextmenu', context)
    element.addEventListener('keydown', keyboard)
    return () => {
      element.removeEventListener('contextmenu', context)
      element.removeEventListener('keydown', keyboard)
    }
  }, [ref, enabled])
  return (node = ref.current) => {
    if (node && enabled) action.current({ element: node as unknown as HTMLElement })
  }
}
