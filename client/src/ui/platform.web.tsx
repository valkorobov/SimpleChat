import { Modal, Pressable, StyleSheet, View } from 'react-native'
import { layout, radius } from './metrics'
import type { MenuProps, PanelProps, SymbolProps } from './platformTypes'
import { useTheme } from './theme'

export function SymbolIcon({ icon: Icon, color, size, bold }: SymbolProps) {
  return <Icon aria-hidden color={color} size={size} strokeWidth={bold ? 2.5 : 2} />
}

export function Panel({ floating, style, children }: PanelProps) {
  const { colors, highContrast } = useTheme()
  return <View style={[style, { backgroundColor: colors.surface, borderRadius: floating ? radius.floating : radius.panel },
    (floating || highContrast) && { borderColor: colors.outline, borderWidth: 1 }]}>
    {children}
  </View>
}

// React Native Web's Modal traps Tab, restores focus on close and routes Escape to the top dialog.
export function Menu({ onBack, onClose, hidden, children }: MenuProps) {
  const { colors } = useTheme()
  return <Modal visible transparent onRequestClose={onBack}>
    <View style={layout.menu}>
      <Pressable onPress={onClose} accessible={false} focusable={false}
        style={[StyleSheet.absoluteFill, { backgroundColor: colors.backdrop }]} />
      {children}
    </View>
    {hidden && <View style={[StyleSheet.absoluteFill, { backgroundColor: colors.canvas }]} />}
  </Modal>
}
