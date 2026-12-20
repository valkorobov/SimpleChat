import type { SFSymbol } from 'expo-symbols'
import type { LucideIcon } from 'lucide-react-native'
import type { PropsWithChildren } from 'react'
import type { StyleProp, ViewStyle } from 'react-native'

export type SymbolProps = {
  icon: LucideIcon
  symbol?: SFSymbol
  size: number
  color: string
  bold?: boolean
}
export type PanelProps = PropsWithChildren<{
  floating?: boolean
  nativeID?: string
  style?: StyleProp<ViewStyle>
}>
export type MenuAnchor = {
  element: HTMLElement
  point?: { x: number; y: number }
}
export type MenuProps = PropsWithChildren<{
  hidden: boolean
  onBack: () => void
  onClose: () => void
  title?: string
  page?: string
  anchor?: MenuAnchor
  detailInset?: number
}>

export type SheetSize = 'compact' | 'medium' | 'large'
export type TabletGeometry = { compact: boolean; top: number; bottom: number }
export type ChatWindowProps = PropsWithChildren<{
  onCompact: (compact: boolean) => void; onTop: (inset: number) => void; safeBottom: number
}>
export type ComposerFieldProps = PropsWithChildren<{ send: () => void; title?: string }>
export type ContextAction = {
  id: string
  title: string
  symbol?: SFSymbol
  reaction?: string
  destructive?: boolean
  selected?: boolean
  run?: () => void
}
export type ContextActionsProps = {
  items: ContextAction[]
  onVisible?: (visible: boolean) => void
  copy?: string
}
