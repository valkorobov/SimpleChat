import { createContext, useCallback, useContext, useEffect, useMemo, useRef, type ComponentProps, type RefObject } from 'react'
import { Keyboard, ScrollView, useWindowDimensions, type KeyboardEvent, type ScrollViewInstance,
  type TextInputInstance, type ViewInstance } from 'react-native'
import { formScrollDelta } from './formGeometry'
import { space } from './metrics'
import { useTheme } from './theme'

type Reveal = (field: TextInputInstance, confirmation: boolean) => void
const FormContext = createContext<{
  request: Reveal
  submit: RefObject<ViewInstance | null>
  view: RefObject<ScrollViewInstance | null>
} | null>(null)
export function useFormScroll() { return useContext(FormContext) }

// UIKit scrolls to the caret. For the last field, include the actual submit
// button, which can wrap at larger Dynamic Type sizes. The keyboard's top
// edge also moves when the QuickType bar appears without a new show event.
export function FormScroll({ children, sheetHeight, ...props }: ComponentProps<typeof ScrollView> & { sheetHeight?: number }) {
  const view = useRef<ScrollViewInstance>(null)
  const submit = useRef<ViewInstance>(null)
  const focus = useRef<{ field: TextInputInstance; confirmation: boolean } | null>(null)
  const offset = useRef(0)
  const keyboardTop = useRef(Keyboard.metrics()?.screenY)
  const { height: windowHeight } = useWindowDimensions()
  const { reduceMotion } = useTheme()
  const reveal = useCallback(() => {
    const input = focus.current
    const scroll = view.current
    if (!scroll || !input?.field.isFocused() || keyboardTop.current === undefined) return
    scroll.measureInWindow((_, top) => {
      input.field.measureInWindow((_, y, __, height) => {
        if (height <= 0) return
        const adjust = (bottom: number) => {
          const keyboard = keyboardTop.current
          if (keyboard === undefined || input !== focus.current || !input.field.isFocused()) return
          const delta = formScrollDelta(windowHeight, sheetHeight, keyboard, top + space.md, y, bottom + space.lg)
          if (Math.abs(delta) > 1) {
            scroll.scrollTo({ y: Math.max(0, offset.current + delta), animated: !reduceMotion })
          }
        }
        if (input.confirmation && submit.current) {
          submit.current.measureInWindow((_, buttonY, __, buttonHeight) => adjust(Math.max(y + height, buttonY + buttonHeight)))
        } else adjust(y + height)
      })
    })
  }, [windowHeight, sheetHeight, reduceMotion])
  const request = useCallback<Reveal>((field, confirmation) => {
    focus.current = { field, confirmation }
    requestAnimationFrame(reveal)
  }, [reveal])
  const context = useMemo(() => ({ request, view, submit }), [request])
  useEffect(() => {
    const position = (event: KeyboardEvent) => {
      keyboardTop.current = event.endCoordinates.screenY
      requestAnimationFrame(reveal)
    }
    const show = Keyboard.addListener('keyboardDidShow', position)
    const resize = Keyboard.addListener('keyboardDidChangeFrame', position)
    const hide = Keyboard.addListener('keyboardDidHide', () => { keyboardTop.current = undefined })
    return () => { show.remove(); resize.remove(); hide.remove() }
  }, [reveal])
  return <ScrollView {...props} ref={view} automaticallyAdjustKeyboardInsets keyboardShouldPersistTaps="handled"
    scrollEventThrottle={16} onScroll={event => { offset.current = event.nativeEvent.contentOffset.y }}
    onContentSizeChange={reveal}>
    <FormContext.Provider value={context}>{children}</FormContext.Provider>
  </ScrollView>
}
