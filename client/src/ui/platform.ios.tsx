import { requireOptionalNativeModule } from 'expo'
import { GlassView, isGlassEffectAPIAvailable, isLiquidGlassAvailable } from 'expo-glass-effect'
import { SymbolView } from 'expo-symbols'
import { useEffect, useState } from 'react'
import { AccessibilityInfo, KeyboardAvoidingView, Modal, Pressable, StyleSheet, View } from 'react-native'
import { isIPhone } from '../platform/iphone'
import { layout, radius } from './metrics'
import type { MenuProps, PanelProps, SymbolProps } from './platformTypes'
import { useTheme } from './theme'
import { watchTransparency } from './transparency'

const symbols = isIPhone && !!requireOptionalNativeModule('SymbolModule')
const available = isIPhone && !!requireOptionalNativeModule('ExpoGlassEffect') &&
  isLiquidGlassAvailable() && isGlassEffectAPIAvailable()

export function SymbolIcon({ icon: Icon, symbol, size, color, bold }: SymbolProps) {
  if (!symbol || !symbols) return <Icon aria-hidden color={color} size={size} strokeWidth={bold ? 2.5 : 2} />
  return <SymbolView aria-hidden name={symbol} size={size} tintColor={color} weight={bold ? 'bold' : 'regular'} />
}

export function Panel({ floating, style, children }: PanelProps) {
  const { colors, scheme, highContrast } = useTheme()
  const [transparent, setTransparent] = useState(false)
  useEffect(() => {
    if (floating && available) return watchTransparency(AccessibilityInfo, setTransparent)
  }, [floating])
  const glass = floating && transparent && !highContrast
  const borderRadius = floating ? radius.floating : radius.panel
  // Only the background changes. The input retains its native view, selection and IME state.
  return <View style={[style, { borderRadius }]}>
    {glass ? <GlassView pointerEvents="none" style={[StyleSheet.absoluteFill, { borderRadius }]}
      glassEffectStyle="regular" colorScheme={scheme} />
      : <View pointerEvents="none" style={[StyleSheet.absoluteFill, { borderRadius, backgroundColor: colors.surface,
        borderWidth: highContrast ? 1 : floating ? StyleSheet.hairlineWidth : 0, borderColor: colors.outline }]} />}
    {children}
  </View>
}

export function Menu({ onBack, onClose, hidden, children }: MenuProps) {
  const { colors } = useTheme()
  return <Modal visible transparent onRequestClose={onBack}>
    <KeyboardAvoidingView behavior="padding" style={layout.menu}
      accessibilityViewIsModal accessibilityElementsHidden={hidden} onAccessibilityEscape={onBack}>
      <Pressable onPress={onClose} accessible={false}
        style={[StyleSheet.absoluteFill, { backgroundColor: colors.backdrop }]} />
      {children}
    </KeyboardAvoidingView>
    {/* Native modals sit above the root privacy cover. */}
    {hidden && <View accessibilityViewIsModal style={[StyleSheet.absoluteFill, { backgroundColor: colors.canvas }]} />}
  </Modal>
}
