import { type LucideIcon } from 'lucide-react-native'
import { ActivityIndicator, Pressable, Text, View } from 'react-native'
import { useTheme } from './theme'

type ButtonProps = { label: string; onPress: () => void; disabled?: boolean; busy?: boolean; icon?: LucideIcon }
export function Action({ label, onPress, disabled, busy, icon: Icon }: ButtonProps) {
  const { colors } = useTheme()
  return <Pressable accessibilityLabel={label} accessibilityRole="button" disabled={disabled || busy}
    onPress={onPress} style={({ pressed }) => ({
      borderRadius: 14, minHeight: 48, paddingVertical: 10, paddingHorizontal: 16, flexDirection: 'row',
      alignItems: 'center', justifyContent: 'center', backgroundColor: colors.accent, gap: 8,
      opacity: disabled ? .5 : pressed ? .8 : 1,
    })}>
    {busy ? <ActivityIndicator color={colors.onAccent} /> : <>
      {Icon && <Icon size={20} color={colors.onAccent} />}
      <Text style={{ fontSize: 16, fontWeight: '600', color: colors.onAccent }}>{label}</Text>
    </>}
  </Pressable>
}

export function IconButton({ label, icon: Icon, onPress }: Required<Pick<ButtonProps, 'label' | 'icon' | 'onPress'>>) {
  const { colors } = useTheme()
  return <Pressable accessibilityLabel={label} accessibilityRole="button" onPress={onPress}
    style={({ pressed }) => ({ borderRadius: 22, height: 44, width: 44, justifyContent: 'center',
      alignItems: 'center', backgroundColor: pressed ? colors.sent : 'transparent' })}>
    <Icon size={22} color={colors.accent} />
  </Pressable>
}

export function Center({ icon: Icon, text, subtitle, action }: {
  icon?: LucideIcon; text: string; subtitle?: string; action?: ButtonProps
}) {
  const { colors } = useTheme()
  return <View style={{ flex: 1, justifyContent: 'center', alignItems: 'center', padding: 24 }}>
    {Icon && <View style={{ padding: 18, borderRadius: 40, backgroundColor: colors.sent, marginBottom: 16 }}>
      <Icon color={colors.accent} size={32} strokeWidth={1.7} />
    </View>}
    <Text style={{ fontSize: 20, lineHeight: 26, fontWeight: '600', textAlign: 'center', color: colors.text }}>{text}</Text>
    {!!subtitle && <Text style={{ fontSize: 16, lineHeight: 22, textAlign: 'center', marginTop: 8,
      maxWidth: 280, color: colors.secondary }}>{subtitle}</Text>}
    {action && <View style={{ marginTop: 20 }}><Action {...action} /></View>}
  </View>
}
