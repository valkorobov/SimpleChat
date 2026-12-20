import { requireOptionalNativeModule } from 'expo'
import { GlassView, isGlassEffectAPIAvailable, isLiquidGlassAvailable } from 'expo-glass-effect'
import { PhoneSymbol } from './PhoneSymbol'
import { ArrowUp, Paperclip, Sticker } from 'lucide-react-native'
import { useEffect, useState } from 'react'
import { AccessibilityInfo, Pressable, StyleSheet, View } from 'react-native'
import { isIPhone } from '../../platform/iphone'
import { dark } from '../../ui/colors'
import { IconButton } from '../../ui/controls'
import { useTheme } from '../../ui/theme'
import { watchTransparency } from './transparency'

const available = isIPhone && !!requireOptionalNativeModule('ExpoGlassEffect') &&
  isLiquidGlassAvailable() && isGlassEffectAPIAvailable()

// Only the background changes. The native text view retains focus, selection and IME state.
export function ComposerBackground() {
  const { colors } = useTheme()
  const [glass, setGlass] = useState(false)
  useEffect(() => {
    if (available) return watchTransparency(AccessibilityInfo, setGlass)
  }, [])
  return glass
    ? <GlassView pointerEvents="none" style={styles.background} glassEffectStyle="regular"
      colorScheme={colors === dark ? 'dark' : 'light'} />
    : <View pointerEvents="none" style={[styles.background, { backgroundColor: colors.surface,
      borderWidth: StyleSheet.hairlineWidth, borderColor: colors.outline }]} />
}

export function ComposerAction({ attach, label, onPress }: {
  attach?: boolean; label: string; onPress: () => void
}) {
  const { colors } = useTheme()
  if (!PhoneSymbol) return <IconButton icon={attach ? Paperclip : Sticker} label={label} onPress={onPress} />
  return <Pressable accessibilityRole="button" accessibilityLabel={label} onPress={onPress}
    style={({ pressed }) => [styles.action, { opacity: pressed ? .55 : 1 }]}>
    <PhoneSymbol name={attach ? 'plus' : 'face.smiling'} size={23} tintColor={colors.accent} />
  </Pressable>
}

export function SendIcon({ color }: { color: string }) {
  return PhoneSymbol ? <PhoneSymbol name="arrow.up" size={21} weight="bold" tintColor={color} />
    : <ArrowUp size={24} strokeWidth={2.5} color={color} />
}

const styles = StyleSheet.create({
  background: { ...StyleSheet.absoluteFill, borderRadius: 27 },
  action: { width: 44, height: 44, alignItems: 'center', justifyContent: 'center' },
})
