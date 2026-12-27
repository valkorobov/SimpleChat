import { useLayoutEffect, useRef, type KeyboardEvent } from 'react'
import { View } from 'react-native'
import { menuPlacement } from './menuPlacement'
import { radius } from './metrics'
import type { MenuProps, PanelProps, SymbolProps } from './platformTypes'
import { useTheme } from './theme'

export function SymbolIcon({ icon: Icon, color, size, bold }: SymbolProps) {
  return <Icon aria-hidden color={color} size={size} strokeWidth={bold ? 2.5 : 2} />
}

export function Panel({ floating, style, nativeID, children }: PanelProps) {
  const { colors, highContrast } = useTheme()
  return <View nativeID={nativeID}
    style={[{ backgroundColor: colors.surface, borderRadius: floating ? radius.floating : radius.panel },
      (floating || highContrast) && { borderColor: highContrast ? colors.outline : colors.divider, borderWidth: 1 }, style]}>
    {children}
  </View>
}

const targets = 'input, textarea, select, a[href], button, [tabindex], [contenteditable="true"]'

function controls(dialog: HTMLDialogElement) {
  return [...dialog.querySelectorAll<HTMLElement>(targets)].filter(el =>
    el.tabIndex >= 0 && !el.matches(':disabled,[aria-disabled="true"]') && el.getClientRects().length)
}

// The browser's top layer makes the rest of the app inert, including the other
// pane. Keep a single dialog while navigating between settings or editing.
export function Menu({ onBack, onClose, title, page, anchor, detailInset = 0, children }: MenuProps) {
  const ref = useRef<HTMLDialogElement>(null)
  const opener = useRef(anchor?.element)
  const pressedHere = useRef<boolean | HTMLElement>(false)
  const last = useRef(new Map<string, string>())
  useLayoutEffect(() => {
    const node = ref.current!
    const trigger = opener.current ?? document.activeElement
    node.showModal()
    return () => {
      node.close()
      if (trigger instanceof HTMLElement && trigger.getClientRects().length) {
        trigger.focus({ preventScroll: true })
      } else {
        // A resize can hide the opening row while its menu is in the top layer.
        const search = document.getElementById('chat-search')
        const target = search?.getClientRects().length ? search : document.getElementById('thread-title')
        target?.focus({ preventScroll: true })
      }
    }
  }, [])

  useLayoutEffect(() => {
    const node = ref.current!
    const viewport = window.visualViewport
    function place() {
      const width = viewport?.width ?? window.innerWidth
      const height = viewport?.height ?? window.innerHeight
      const left = viewport?.offsetLeft ?? 0
      const top = viewport?.offsetTop ?? 0
      const inset = width - detailInset >= 400 ? detailInset : 0
      node.style.maxWidth = Math.max(0, width - inset - 16) + 'px'
      node.style.maxHeight = Math.max(0, height - 16) + 'px'
      const rect = node.getBoundingClientRect()
      const source = anchor?.element.getBoundingClientRect()
      const position = source?.width && source.height
        ? menuPlacement({ width, height, top, left }, rect, source, anchor?.point)
        : { left: left + (width + inset - rect.width) / 2, top: top + (height - rect.height) / 2 }
      node.style.top = position.top + 'px'
      node.style.left = position.left + 'px'
    }
    place()
    const observer = new ResizeObserver(place)
    observer.observe(node)
    if (anchor) observer.observe(anchor.element)
    viewport?.addEventListener('resize', place)
    viewport?.addEventListener('scroll', place)
    window.addEventListener('resize', place)
    return () => {
      observer.disconnect()
      viewport?.removeEventListener('resize', place)
      viewport?.removeEventListener('scroll', place)
      window.removeEventListener('resize', place)
    }
  }, [anchor, detailInset])

  useLayoutEffect(() => {
    const node = ref.current!
    const actions = controls(node)
    const saved = last.current.get(page)
    const prior = saved && actions.find(el => el.getAttribute('aria-label') === saved)
    const first = anchor && actions.find(el => !el.closest('[data-sc="dialog-header"]'))
    const focus = prior || first || actions[0]
    focus?.focus()
  }, [page, anchor])

  function navigate(event: KeyboardEvent<HTMLDialogElement>) {
    const { key, shiftKey, currentTarget: node } = event
    // A call menu can open a second modal inside this settings dialog.
    if (event.target instanceof Element && event.target.closest('dialog') !== node) return
    const next = key === 'ArrowDown' || key === 'ArrowRight'
    const previous = key === 'ArrowUp' || key === 'ArrowLeft'
    if (key !== 'Tab' && !(anchor && (next || previous || key === 'Home' || key === 'End'))) return
    const items = controls(node)
    if (!items.length) return
    const index = items.findIndex(el => el === document.activeElement)
    const delta = previous || (key === 'Tab' && shiftKey) ? -1 : 1
    const to = key === 'Home' ? 0 : key === 'End' ? items.length - 1 : (index + delta + items.length) % items.length
    event.preventDefault()
    items[to].focus()
  }

  return <dialog ref={ref} aria-label={title} className="sc-dialog" data-popup={!!anchor}
    onFocus={event => {
      const label = event.target.getAttribute('aria-label')
      if (label && !event.target.closest('[data-sc="dialog-header"]')) last.current.set(page, label)
    }}
    onKeyDownCapture={navigate}
    onKeyDown={event => {
      // Repeated native dialog cancellations may be non-cancelable. Handle
      // Escape before that default so each press pops exactly one step.
      if (event.key !== 'Escape' || event.defaultPrevented || event.nativeEvent.isComposing || event.keyCode === 229) return
      event.preventDefault()
      if (!event.repeat) onBack()
    }}
    onPointerDownCapture={() => { pressedHere.current = true }}
    onPointerCancelCapture={() => { pressedHere.current = false }}
    onClickCapture={event => {
      // Releasing a long press can synthesize a click on the newly opened
      // backdrop or an action under the finger. Keyboard clicks have detail 0.
      if (event.detail && pressedHere.current !== true && pressedHere.current !== event.target) {
        event.preventDefault()
        event.stopPropagation()
      }
      // Chromium forwards the label click to its input with the same detail
      // and no second pointerdown. Only that specific control may follow.
      const control = event.target instanceof Element && event.target.closest('label')?.control
      pressedHere.current = !event.defaultPrevented && control && control !== event.target ? control : false
    }}
    onCancel={event => { event.preventDefault(); onBack() }}
    onClick={event => {
      if (event.target !== event.currentTarget) return
      const { left, top, right, bottom } = event.currentTarget.getBoundingClientRect()
      if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) onClose()
    }}>
    {children}
  </dialog>
}
