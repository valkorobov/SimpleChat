import { Check } from 'lucide-react-native'
import { Platform, Pressable, View } from 'react-native'
import { AppText } from './controls'
import { layout, radius, space } from './metrics'
import { SymbolIcon } from './platform'
import { useTheme } from './theme'

export function CheckRow({ label, detail, checked, onChange, busy = false }: {
  label: string; detail?: string; checked: boolean; onChange: (value: boolean) => void; busy?: boolean
}) {
  const { colors } = useTheme()
  const name = detail ? label + ' · ' + detail : label
  // Keep the focused checkbox in place while the server saves a review step.
  // A native disabled input would lose keyboard focus in Chromium.
  if (Platform.OS === 'web') return <label data-sc="row" aria-disabled={busy} style={{
    ...layout.row, display: 'flex', paddingInline: space.sm, borderRadius: radius.field,
  }}>
    <input type="checkbox" checked={checked} aria-label={name} aria-disabled={busy} aria-busy={busy}
      style={{ width: 24, height: 24, margin: 0, flexShrink: 0 }}
      onClick={event => { if (busy) event.preventDefault() }}
      onChange={event => { if (!busy) onChange(event.currentTarget.checked) }} />
    <span style={{ flex: 1, color: colors.text, font: '16px/22px system-ui, sans-serif' }}>{label}</span>
  </label>

  return <Pressable accessibilityRole="checkbox" accessibilityLabel={name} disabled={busy}
    accessibilityState={{ checked, disabled: busy, busy }} onPress={() => onChange(!checked)}
    style={({ pressed }) => [layout.row, { paddingHorizontal: space.sm, borderRadius: radius.field,
      backgroundColor: pressed ? colors.pressed : 'transparent' }]}>
    <View style={{ width: 24, height: 24, alignItems: 'center', justifyContent: 'center',
      borderColor: checked ? colors.accent : colors.outline, borderWidth: 1, borderRadius: 6,
      backgroundColor: checked ? colors.accent : colors.surface }}>
      {checked && <SymbolIcon icon={Check} symbol="checkmark" size={16} color={colors.onAccent} bold />}
    </View>
    <AppText style={{ flex: 1 }}>{label}</AppText>
  </Pressable>
}
