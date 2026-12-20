import { ShieldCheck } from 'lucide-react-native'
import { View } from 'react-native'
import { SymbolIcon } from '../../ui/platform'
import { useTheme } from '../../ui/theme'

export function Shield({ size }: { size: number }) {
  const { colors } = useTheme()
  return <View aria-hidden style={{ width: size, height: size, borderRadius: size / 2,
    alignItems: 'center', justifyContent: 'center', backgroundColor: colors.accent }}>
    <SymbolIcon icon={ShieldCheck} symbol="checkmark.shield.fill" color={colors.onAccent} size={26} />
  </View>
}
