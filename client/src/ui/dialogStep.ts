import { createContext, useContext, useLayoutEffect, useRef } from 'react'
import type { ViewInstance } from 'react-native'

// Only the web dialog provides this. Native sheets own their navigation stack.
type Register = (back: () => void) => () => void
export const DialogBack = createContext<Register | null>(null)

export function useDialogBack(active: boolean, back: () => void) {
  const register = useContext(DialogBack)
  const current = useRef(back)
  useLayoutEffect(() => { current.current = back })
  useLayoutEffect(() => {
    if (active && register) return register(() => current.current())
  }, [active, register])
}

// A step can replace a form without replacing its surrounding dialog. Focus a
// specific safe action, or the first required field within the supplied form.
export function useStepFocus(step: string | boolean | undefined) {
  const dialog = useContext(DialogBack)
  const ref = useRef<ViewInstance>(null)
  useLayoutEffect(() => {
    if (!dialog || !step || !(ref.current instanceof HTMLElement)) return
    const root = ref.current
    const destination = root.querySelector<HTMLElement>('input:enabled,textarea:enabled')
      ?? root.querySelector<HTMLElement>('[role="button"]:not([aria-disabled="true"])')
      ?? root
    destination.focus()
  }, [dialog, step])
  return ref
}

// Match the exact command when the list remounts, including several devices
// with the same label. The key stays in memory and never enters the DOM.
export function useStepTrigger(active: boolean) {
  const dialog = useContext(DialogBack)
  const source = useRef<string | null>(null)
  const target = useRef<ViewInstance | null>(null)
  useLayoutEffect(() => {
    if (active || !dialog || source.current === null) return
    // The operation may have removed the very session or key that launched it.
    const node = target.current
    if (node instanceof HTMLElement && node.isConnected && !node.matches('[aria-disabled="true"]')) node.focus()
    else document.querySelector<HTMLElement>('.sc-dialog[open] [data-sc="dialog-header"] [role="button"]')?.focus()
    source.current = null
    target.current = null
  }, [active, dialog])
  return (key: string, open: () => void) => ({
    ref: (node: ViewInstance | null) => { if (node && source.current === key) target.current = node },
    onPress: () => {
      if (dialog) source.current = key
      open()
    },
  })
}
