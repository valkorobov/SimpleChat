import { requireNativeView, requireOptionalNativeModule } from 'expo'
import { useLayoutEffect, useRef } from 'react'
import { type NativeSyntheticEvent, type ViewProps } from 'react-native'
import type { ContextAction, ContextActionsProps } from './platformTypes'

type Bridge = { copyText: (text: string) => Promise<void> }
type NativeProps = ViewProps & {
  items: Omit<ContextAction, 'run'>[]
  onMenuVisibility: (event: NativeSyntheticEvent<{ visible: boolean }>) => void
  onMenuChoice: (event: NativeSyntheticEvent<{ id: string }>) => void
}
const bridge = requireOptionalNativeModule<Bridge>('ChatInteractions')
const Anchor = bridge && requireNativeView<NativeProps>('ChatInteractions', 'ContextActionsView')
export const nativeActions = !!Anchor
export function getCopyText() {
  return bridge?.copyText.bind(bridge)
}

export function ContextActions({ items, onVisible, copy }: ContextActionsProps) {
  const visible = useRef(false)
  const notify = useRef(onVisible)
  useLayoutEffect(() => { notify.current = onVisible })
  useLayoutEffect(() => () => {
    if (visible.current) notify.current?.(false)
  }, [])
  if (!Anchor) return null
  return <Anchor pointerEvents="none" aria-hidden style={{ position: 'absolute' }}
    items={items.map(({ run, ...item }) => item)}
    onMenuVisibility={({ nativeEvent }) => {
      visible.current = nativeEvent.visible
      notify.current?.(visible.current)
    }}
    onMenuChoice={({ nativeEvent }) => {
      // Recheck the latest permissions after UIKit has presented its snapshot.
      const item = items.find(item => item.id === nativeEvent.id)
      if (item?.id === 'copy' && copy) void bridge?.copyText(copy)
      else item?.run?.()
    }} />
}
