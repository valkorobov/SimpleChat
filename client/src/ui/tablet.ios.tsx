import { requireNativeView, requireOptionalNativeModule } from 'expo'
import { createContext, useContext, useState } from 'react'
import { StyleSheet, View, type NativeSyntheticEvent, type ViewProps } from 'react-native'
import { isIPad } from '../platform/apple'
import type { ChatWindowProps, ComposerFieldProps, TabletGeometry } from './platformTypes'

// Older development builds can still use the standard keyboard avoidance.
const hasLayout = !!requireOptionalNativeModule<{ tabletLayout?: boolean }>('ChatInteractions')?.tabletLayout
const Guide = isIPad && hasLayout && requireNativeView<ViewProps & {
  onGeometry: (event: NativeSyntheticEvent<TabletGeometry>) => void
}>('ChatInteractions', 'TabletWindowView')
const Field = hasLayout && requireNativeView<ViewProps & {
  sendTitle?: string; onSend: () => void
}>('ChatInteractions', 'TabletComposerView')

// Only the two panes need keyboard updates. Avoid rerendering the navigation
// stack and every chat context consumer on each change of the keyboard frame.
const Inset = createContext<number | undefined>(undefined)
export function useKeyboardInset() { return useContext(Inset) }

export function ChatWindow({ onCompact, onTop, safeBottom, children }: ChatWindowProps) {
  const [overlap, setOverlap] = useState(0)
  if (!Guide) return children
  return <Inset.Provider value={Math.max(0, overlap - safeBottom)}>
    <Guide pointerEvents="none" aria-hidden style={StyleSheet.absoluteFill}
      onGeometry={({ nativeEvent }) => {
        onCompact(nativeEvent.compact)
        onTop(nativeEvent.top)
        setOverlap(nativeEvent.bottom)
      }} />
    {children}
  </Inset.Provider>
}

export function ComposerField({ send, title, children }: ComposerFieldProps) {
  return Field ? <Field sendTitle={isIPad ? title : undefined} onSend={send}>{children}</Field> : <View>{children}</View>
}
