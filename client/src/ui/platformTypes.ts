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
  style?: StyleProp<ViewStyle>
}>
export type MenuProps = PropsWithChildren<{
  hidden: boolean
  onBack: () => void
  onClose: () => void
}>
