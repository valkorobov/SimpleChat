import { ChevronRight, type LucideIcon } from 'lucide-react-native'
import { useState, type ComponentPropsWithRef } from 'react'
import { ActivityIndicator, Platform, Pressable, StyleSheet, Text, TextInput, View, type TextProps } from 'react-native'
import type { Palette } from './colors'
import { layout, radius, space, textRamp, typography } from './metrics'
import { SymbolIcon } from './platform'
import type { SymbolProps } from './platformTypes'
import { useTheme } from './theme'

type TextRole = keyof typeof typography
type Tone = keyof Pick<Palette, 'text' | 'accent' | 'secondary' | 'danger' | 'onAccent' | 'onDisabled' | 'onDanger'>

export function AppText({ variant = 'body', tone = 'text', style, ...props }: TextProps & {
  variant?: TextRole; tone?: Tone
}) {
  const { colors } = useTheme()
  return <Text dynamicTypeRamp={textRamp[variant]} {...props}
    style={[typography[variant], { color: colors[tone] }, style]} />
}

export function Notice({ text }: { text: string }) {
  return <AppText accessibilityRole="alert" accessibilityLiveRegion="polite" tone="danger">{text}</AppText>
}

export function Separator() {
  const { colors, highContrast } = useTheme()
  return <View style={{ backgroundColor: colors.divider, height: highContrast ? 1 : StyleSheet.hairlineWidth }} />
}

type ButtonProps = {
  label: string
  onPress: () => void
  disabled?: boolean
  busy?: boolean
  icon?: LucideIcon
  symbol?: SymbolProps['symbol']
  danger?: boolean
}

export function Action({ label, onPress, disabled = false, busy = false, icon, symbol, danger }: ButtonProps) {
  const { colors } = useTheme()
  const tone = disabled && !busy ? 'onDisabled' : danger ? 'onDanger' : 'onAccent'
  const backgroundColor = disabled && !busy ? colors.disabled : danger ? colors.danger : colors.accent
  return <Pressable accessibilityLabel={label} accessibilityRole="button"
    aria-busy={busy} disabled={disabled || busy} onPress={onPress}
    style={({ pressed }) => [styles.action, { backgroundColor }, pressed && { opacity: 0.86 }]}>
    {busy ? <ActivityIndicator color={colors[tone]} /> : <>
      {icon && <SymbolIcon icon={icon} symbol={symbol} size={20} color={colors[tone]} />}
      <AppText variant="headline" tone={tone} style={styles.centered}>{label}</AppText>
    </>}
  </Pressable>
}

export function IconButton({ label, icon, symbol, onPress, selected, disabled = false, busy = false, danger }:
  ButtonProps & { icon: LucideIcon; selected?: boolean }) {
  const { colors } = useTheme()
  const color = disabled ? colors.onDisabled : danger ? colors.danger : colors.accent
  return <Pressable accessibilityLabel={label} accessibilityRole="button" disabled={disabled || busy}
    aria-busy={busy} aria-pressed={Platform.OS === 'web' ? selected : undefined}
    accessibilityState={{ selected }} onPress={onPress}
    style={({ pressed }) => [layout.icon, { backgroundColor: disabled ? colors.disabled :
      pressed ? colors.pressed : selected ? colors.selected : 'transparent' }]}>
    {busy ? <ActivityIndicator color={color} /> : <SymbolIcon icon={icon} symbol={symbol} size={22} color={color} />}
  </Pressable>
}

export function ListRow({ label, subtitle, icon, symbol, onPress, danger, busy = false, disabled = false,
  disclosure, checked, action }: ButtonProps & {
  subtitle?: string; disclosure?: boolean; checked?: boolean; action?: boolean
}) {
  const { colors } = useTheme()
  const tone = disabled ? 'onDisabled' : danger ? 'danger' : action ? 'accent' : 'text'
  const iconColor = disabled || danger ? colors[tone] : colors.accent
  return <Pressable accessibilityLabel={label} accessibilityHint={subtitle}
    accessibilityRole={checked === undefined ? 'button' : 'radio'}
    aria-checked={checked} aria-busy={busy} disabled={disabled || busy} onPress={onPress}
    style={({ pressed }) => [layout.row, styles.option, { backgroundColor: disabled ? colors.disabled :
      pressed ? colors.pressed : checked ? colors.selected : 'transparent' }]}>
    {icon && <SymbolIcon icon={icon} symbol={symbol} size={20} color={iconColor} />}
    <View style={styles.grow}>
      <AppText tone={tone}>{label}</AppText>
      {!!subtitle && <AppText variant="callout" tone="secondary">{subtitle}</AppText>}
    </View>
    {busy ? <ActivityIndicator color={iconColor} /> : checked !== undefined ?
      <View style={[styles.radio, { borderWidth: checked ? 5 : 1, borderColor: checked ? colors.accent : colors.outline }]} /> :
      disclosure && <SymbolIcon icon={ChevronRight} symbol="chevron.forward" size={17} color={colors.secondary} />}
  </Pressable>
}

// Keep the same native input while editing, including when a theme, error or busy state changes.
export function Field({ icon, symbol, invalid, trailing, style, onFocus, onBlur, ...props }:
  ComponentPropsWithRef<typeof TextInput> & {
    icon?: LucideIcon; symbol?: SymbolProps['symbol']; invalid?: boolean; trailing?: React.ReactNode
  }) {
  const { colors, highContrast } = useTheme()
  const [focused, setFocused] = useState(false)
  const disabled = props.editable === false || props.readOnly
  return <View style={[styles.field, {
    backgroundColor: disabled ? colors.disabled : colors.surface,
    borderColor: invalid ? colors.danger : colors.outline, borderWidth: highContrast ? 2 : 1,
  }, focused && layout.focus, focused && { outlineColor: colors.focus }]}>
    {icon && <SymbolIcon icon={icon} symbol={symbol} size={19} color={colors.secondary} />}
    <TextInput placeholderTextColor={colors.placeholder} selectionColor={colors.accent} {...props}
      aria-invalid={Platform.OS === 'web' ? invalid : undefined}
      onFocus={event => { setFocused(true); onFocus?.(event) }}
      onBlur={event => { setFocused(false); onBlur?.(event) }}
      style={[styles.grow, styles.input, { color: disabled ? colors.onDisabled : colors.text },
        props.multiline && styles.multiline, !!trailing && { paddingRight: 0 }, style]} />
    {trailing}
  </View>
}

export function Center({ icon, symbol, text, subtitle, action }: {
  icon?: LucideIcon; symbol?: SymbolProps['symbol']; text: string; subtitle?: string; action?: ButtonProps
}) {
  const { colors } = useTheme()
  return <View style={styles.empty}>
    {icon && <View style={[styles.badge, { backgroundColor: colors.selected }]}>
      <SymbolIcon icon={icon} symbol={symbol} size={28} color={colors.accent} />
    </View>}
    <AppText variant="title" style={styles.centered}>{text}</AppText>
    {!!subtitle && <AppText tone="secondary" style={[styles.centered, { maxWidth: 280 }]}>{subtitle}</AppText>}
    {action && <View style={{ marginTop: space.xs }}><Action {...action} /></View>}
  </View>
}

const styles = StyleSheet.create({
  action: { ...layout.row, justifyContent: 'center', borderRadius: radius.button, paddingVertical: 10,
    paddingHorizontal: space.lg, gap: space.sm },
  grow: { flex: 1, minWidth: 0 },
  centered: { textAlign: 'center', flexShrink: 1 },
  option: { borderRadius: radius.field, paddingHorizontal: space.md, paddingVertical: space.sm },
  radio: { width: 18, height: 18, borderRadius: 9 },
  field: { flexDirection: 'row', alignItems: 'center', borderRadius: radius.field, paddingLeft: space.md, gap: space.sm },
  input: { minHeight: 46, paddingVertical: space.md, paddingRight: space.md, fontSize: typography.body.fontSize, outlineWidth: 0 },
  multiline: { minHeight: 96, textAlignVertical: 'top', lineHeight: typography.body.lineHeight },
  empty: { flex: 1, justifyContent: 'center', alignItems: 'center', padding: space.xxl, gap: space.lg },
  badge: { padding: 18, borderRadius: 40 },
})
