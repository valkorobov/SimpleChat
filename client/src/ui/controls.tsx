import { isDevice } from 'expo-device'
import { Check, ChevronRight, type LucideIcon } from 'lucide-react-native'
import { createContext, useContext, useEffect, useEffectEvent, useId, useImperativeHandle, useRef, useState,
  type ComponentPropsWithRef, type ReactNode, type Ref } from 'react'
import { AccessibilityInfo, ActivityIndicator, AppState, Platform, Pressable, StyleSheet, Text, TextInput, View,
  type TextProps, type ViewInstance } from 'react-native'
import { isIOS, isIPad } from '../platform/apple'
import type { Palette } from './colors'
import { useFormScroll } from './FormScroll'
import { layout, radius, space, textRamp, typography } from './metrics'
import { SymbolIcon } from './platform'
import type { SymbolProps } from './platformTypes'
import { useTheme } from './theme'

type TextRole = keyof typeof typography
type Tone = keyof Pick<Palette, 'text' | 'accent' | 'secondary' | 'danger' | 'onAccent' | 'onDisabled' | 'onDanger'>

export function AppText({ variant = 'body', tone = 'text', style, headingLevel = 2, ...props }: TextProps & {
  variant?: TextRole; tone?: Tone; headingLevel?: 1 | 2 | 3
}) {
  const { colors } = useTheme()
  return <Text dynamicTypeRamp={textRamp[variant]} {...props}
    {...(Platform.OS === 'web' && props.accessibilityRole === 'header' && { 'aria-level': headingLevel })}
    style={[typography[variant], { color: colors[tone] }, tone === 'danger' && { fontWeight: '700' }, style]} />
}

// A sheet can leave previous pages mounted. Never speak their background updates
// or replay an old result when the user returns to the page.
export const AnnouncementsActive = createContext(true)

function useAnnouncement(text: string) {
  const active = useContext(AnnouncementsActive)
  const announce = useEffectEvent(() => {
    if (active && AppState.currentState === 'active') {
      AccessibilityInfo.announceForAccessibilityWithOptions(text, { queue: true })
    }
  })
  useEffect(() => {
    if (!isIOS || !text) return
    // Saving a credential pops its detail page during layout. Read visibility
    // after that transition and cancel if a newer result replaces this one.
    const frame = requestAnimationFrame(() => announce())
    return () => cancelAnimationFrame(frame)
  }, [text])
}

// Only supply public, localized outcomes here. Keep codes, file names, byte
// counts and message content out of the announcement queue.
export function StatusText({ children, ...props }: ComponentPropsWithRef<typeof AppText> & { children: string }) {
  useAnnouncement(children)
  return <AppText role="status" accessibilityLiveRegion="polite" {...props}>{children}</AppText>
}

export function Notice({ text, nativeID }: { text: string; nativeID?: string }) {
  useAnnouncement(text)
  return <AppText nativeID={nativeID} accessibilityRole="alert" accessibilityLiveRegion="polite" tone="danger">{text}</AppText>
}

// Decorative only. A loading message or the busy control supplies the name.
export function Spinner({ color, style }: Pick<ComponentPropsWithRef<typeof ActivityIndicator>, 'color' | 'style'>) {
  const { reduceMotion } = useTheme()
  return reduceMotion
    ? <View aria-hidden style={[{ width: 18, height: 18, borderRadius: 9, borderWidth: 3,
      borderColor: color, borderTopColor: 'transparent' }, style]} />
    : <ActivityIndicator aria-hidden color={color} style={style} />
}

export function Loading({ text, fill }: { text: string; fill?: boolean }) {
  const { colors } = useTheme()
  return <View style={[{ alignItems: 'center', justifyContent: 'center', gap: space.sm, paddingVertical: space.md },
    fill && { flex: 1 }]}>
    <Spinner color={colors.accent} />
    <AppText role="status" accessibilityLiveRegion="polite" tone="secondary" style={styles.centered}>{text}</AppText>
  </View>
}

export function Separator() {
  const { colors, highContrast } = useTheme()
  return <View style={{ backgroundColor: colors.divider, height: highContrast ? 1 : StyleSheet.hairlineWidth }} />
}

export function ActionGroup({ children, inline = false }: { children: ReactNode; inline?: boolean }) {
  if (Platform.OS !== 'web') return <>{children}</>
  const Group = inline ? 'span' : 'div'
  return <Group style={{
    display: inline ? 'inline-flex' : 'flex', flexDirection: 'column', gap: space.sm, maxWidth: '100%',
    ...(inline && { verticalAlign: 'middle', whiteSpace: 'normal' }),
  }} onTouchEndCapture={event => {
    // Touch browsers can redirect a gap tap to the nearest button or link.
    // Only cancel that click if the finger actually landed on the empty group background.
    const touch = event.changedTouches[0]
    if (!touch || event.touches.length || !event.cancelable) return
    if (document.elementFromPoint(touch.clientX, touch.clientY) === event.currentTarget) event.preventDefault()
  }}>{children}</Group>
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

export function Action({ label, onPress, disabled = false, busy = false, icon, symbol, danger, confirmation, secondary }:
  ButtonProps & { confirmation?: boolean; secondary?: boolean }) {
  const submit = useFormScroll()?.submit
  const { colors } = useTheme()
  const tone = disabled && !busy ? 'onDisabled' : danger ? 'onDanger' : secondary ? 'text' : 'onAccent'
  const backgroundColor = disabled && !busy ? colors.disabled : danger ? colors.danger : secondary ? colors.surface : colors.accent
  return <Pressable ref={confirmation ? submit : undefined} accessibilityLabel={label} accessibilityRole="button"
    {...(Platform.OS === 'web' && { dataSet: { sc: secondary ? 'row' : 'primary' } })}
    aria-busy={busy} disabled={disabled || busy} onPress={onPress}
    style={({ pressed }) => [styles.action, { backgroundColor },
      secondary && { borderWidth: 1, borderColor: colors.outline },
      pressed && { backgroundColor: secondary ? colors.pressed : danger ? colors.secondary : colors.text }]}>
    {busy ? <Spinner color={colors[tone]} /> : <>
      {icon && <SymbolIcon icon={icon} symbol={symbol} size={20} color={colors[tone]} />}
      <AppText variant="headline" tone={tone} style={styles.centered}>{label}</AppText>
    </>}
  </Pressable>
}

export function IconButton({ label, icon, symbol, onPress, selected, disabled = false, busy = false, danger, ref }:
  ButtonProps & { icon: LucideIcon; selected?: boolean; ref?: Ref<ViewInstance> }) {
  const { colors } = useTheme()
  const color = disabled ? colors.onDisabled : danger ? colors.danger : selected ? colors.accent : colors.text
  return <Pressable ref={ref} accessibilityLabel={label} accessibilityRole="button" disabled={disabled || busy}
    {...(Platform.OS === 'web' && { dataSet: { sc: 'icon' } })}
    aria-busy={busy} aria-pressed={Platform.OS === 'web' ? selected : undefined}
    accessibilityState={{ selected }} onPress={onPress}
    style={({ pressed }) => [layout.icon, isIPad && !disabled && !busy && { cursor: 'pointer' },
      { backgroundColor: disabled ? colors.disabled :
      pressed ? colors.pressed : selected ? colors.selected : 'transparent' }]}>
    {busy ? <Spinner color={color} /> : <SymbolIcon icon={icon} symbol={symbol} size={22} color={color} />}
  </Pressable>
}

export function ListRow({ label, subtitle, value, hint, icon, symbol, onPress, danger, busy = false, disabled = false,
  disclosure, checked, action, ref, testID }: ButtonProps & {
  subtitle?: string; value?: string; hint?: string; disclosure?: boolean; checked?: boolean; action?: boolean
  ref?: Ref<ViewInstance>; testID?: string
}) {
  const { colors } = useTheme()
  const tone = disabled ? 'onDisabled' : danger ? 'danger' : action ? 'accent' : 'text'
  const iconColor = colors[tone]
  return <Pressable ref={ref} testID={testID} accessibilityLabel={label} accessibilityHint={hint ?? subtitle}
    tabIndex={Platform.OS === 'web' && checked === false ? -1 : undefined}
    {...(Platform.OS === 'web' && { dataSet: { sc: 'row' } })}
    accessibilityValue={value ? { text: value } : undefined}
    accessibilityRole={checked === undefined ? 'button' : 'radio'}
    aria-checked={checked} aria-busy={busy} disabled={disabled || busy} onPress={onPress}
    style={({ pressed }) => [layout.row, styles.option, { backgroundColor: disabled && !isIOS ? colors.disabled :
      pressed ? colors.pressed : checked && !isIOS ? colors.selected : 'transparent' }]}>
    {icon && <SymbolIcon icon={icon} symbol={symbol} size={20} color={iconColor} />}
    <View style={styles.grow}>
      {value ? <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', columnGap: space.sm }}>
        <AppText tone={tone}>{label}</AppText>
        <AppText tone="secondary">{value}</AppText>
      </View> : <AppText tone={tone}>{label}</AppText>}
      {!!subtitle && <AppText variant="callout" tone="secondary">{subtitle}</AppText>}
    </View>
    {busy ? <Spinner color={iconColor} /> : checked !== undefined ?
      isIOS ? checked && <SymbolIcon icon={Check} symbol="checkmark" size={19} color={colors.accent} /> :
        <View style={[styles.radio, { borderWidth: checked ? 5 : 1, borderColor: checked ? colors.accent : colors.outline }]} /> :
      disclosure && <SymbolIcon icon={ChevronRight} symbol="chevron.forward" size={17} color={colors.secondary} />}
  </Pressable>
}

// RCTUITextView appends the placeholder to the label while empty. Once
// editing starts it stops doing so, but VoiceOver still needs the field name.
export function multilinePrompt(label: string, value: string) {
  return { multiline: true, placeholder: label, accessibilityLabel: isIOS && !value ? undefined : label }
}

// Keep the same native input while editing, including when a theme, error or busy state changes.
export function Field({ ref, icon, symbol, invalid, trailing, style, onFocus, onBlur, confirmation, inset, search, label, ...props }:
  ComponentPropsWithRef<typeof TextInput> & {
    icon?: LucideIcon; symbol?: SymbolProps['symbol']; invalid?: boolean; trailing?: React.ReactNode
    confirmation?: boolean; inset?: boolean; search?: boolean; label?: string
  }) {
  const { colors, highContrast } = useTheme()
  const reveal = useFormScroll()?.request
  const native = useRef<React.ComponentRef<typeof TextInput>>(null)
  const generatedID = useId()
  const id = props.nativeID ?? (label && Platform.OS === 'web' ? generatedID : undefined)
  useImperativeHandle(ref, () => native.current!, [])
  const [focused, setFocused] = useState(false)
  const disabled = props.editable === false || props.readOnly
  // UIKit's newPassword hint can replace the entire value at every keystroke
  // in Simulator. Keep secure entry and keep AutoFill on physical devices.
  const skipSuggestion = Platform.OS === 'ios' && !isDevice && props.autoComplete === 'new-password'
  const field = <View {...(Platform.OS === 'web' && { dataSet: { sc: 'field' } })} style={[styles.field, {
    backgroundColor: disabled ? colors.disabled : colors.surface,
    borderColor: invalid ? colors.danger : colors.outline, borderWidth: highContrast ? 2 : inset && !search && !invalid ? 0 : 1,
  }, search && { borderRadius: radius.round, backgroundColor: colors.reaction },
    focused && layout.focus, focused && { outlineColor: colors.focus }]}>
    {icon && <SymbolIcon icon={icon} symbol={symbol} size={19} color={colors.secondary} />}
    <TextInput ref={native} placeholderTextColor={colors.placeholder} selectionColor={colors.accent}
      accessibilityLabel={Platform.OS === 'web' ? undefined : label}
      {...(search && (Platform.OS === 'web' ? { role: 'searchbox' as const } : { accessibilityRole: 'search' as const }))}
      {...props}
      nativeID={id}
      autoComplete={skipSuggestion ? 'off' : props.autoComplete}
      aria-invalid={Platform.OS === 'web' ? invalid : undefined}
      onFocus={event => {
        setFocused(true)
        if (native.current) reveal?.(native.current, !!confirmation)
        onFocus?.(event)
      }}
      onBlur={event => { setFocused(false); onBlur?.(event) }}
      style={[styles.grow, styles.input, { color: disabled ? colors.onDisabled : colors.text },
        props.multiline && styles.multiline, !!trailing && { paddingRight: 0 }, style]} />
    {trailing}
  </View>
  if (!label) return field
  return <View style={{ gap: search ? space.xs : space.sm }}>
    <AppText variant={search ? 'caption' : 'callout'} tone={search ? 'secondary' : 'text'}
      style={{ fontWeight: '500' }} onPress={Platform.OS === 'web' ? undefined : () => native.current?.focus()}>
      {Platform.OS === 'web' ? <label htmlFor={id}>{label}</label> : label}
    </AppText>
    {field}
  </View>
}

export function Center({ icon, symbol, text, subtitle, action }: {
  icon?: LucideIcon; symbol?: SymbolProps['symbol']; text: string; subtitle?: string; action?: ButtonProps
}) {
  const { colors } = useTheme()
  return <View style={styles.empty}>
    {icon && <View style={[styles.badge, { backgroundColor: colors.selected }]}>
      <SymbolIcon icon={icon} symbol={symbol} size={28} color={colors.text} />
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
