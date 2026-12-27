import { ChevronRight, type LucideIcon } from 'lucide-react-native'
import { useEffect, useImperativeHandle, useLayoutEffect, useRef, useState, type ReactNode, type Ref } from 'react'
import { Platform, Pressable, View, type ViewInstance } from 'react-native'
import type { Profile } from '../../api/chat'
import { isIOS } from '../../platform/apple'
import { Avatar } from '../../ui/Avatar'
import { Action, AppText, ListRow, Loading, Notice } from '../../ui/controls'
import { useDialogBack } from '../../ui/dialogStep'
import { ContextActions } from '../../ui/interactions'
import { layout, radius, space, target } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import type { ContextAction, SymbolProps } from '../../ui/platformTypes'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { groupError, groups } from './strings'

// An operation can finish after the dialog closes. Refresh the session's data
// even on a lost response, but never navigate away from a newly opened screen.
export function useGroupTask() {
  const { reloadChats } = useChats()
  const mounted = useRef(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  async function run<T>(task: () => Promise<T>, done?: (result: T) => void) {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      const result = await task()
      if (mounted.current) done?.(result)
    } catch (reason) {
      if (mounted.current) setError(groupError(reason))
    } finally {
      reloadChats()
      if (mounted.current) setBusy(false)
    }
  }
  return { busy, run, feedback: error ? <Notice text={error} /> : null }
}

export { Notice as ErrorText }

export function Note({ children }: { children: ReactNode }) {
  return <AppText tone="secondary" variant="callout">{children}</AppText>
}

export function Label({ children }: { children: ReactNode }) {
  return <AppText accessibilityRole="header" variant="headline">{children}</AppText>
}

export function LoadState({ pending, retry, loading }: { pending: boolean; retry: () => void; loading: string }) {
  return pending ? <Loading text={loading} /> : <>
    <Notice text={groups.loadFailed} />
    <Action label={ru.tryAgain} onPress={retry} />
  </>
}

export function Section({ children }: { children: ReactNode }) {
  const { colors } = useTheme()
  return <View style={isIOS && { backgroundColor: colors.surface, borderRadius: radius.panel,
    padding: space.xs, overflow: 'hidden' }}>{children}</View>
}

export function Person({ person, subtitle, onPress, actions }: {
  person: Profile & { avatar_id?: string | null }; subtitle?: string; onPress?: () => void
  actions?: ContextAction[]
}) {
  const { colors } = useTheme()
  const row = <>
    <Avatar name={person.display_name} size={40}
      accountId={person.avatar_id ? person.account_id : undefined} revision={person.avatar_id} />
    <View style={{ flex: 1 }}>
      <AppText variant="headline">{person.display_name}</AppText>
      <Note>@{person.username}{subtitle ? ' · ' + subtitle : ''}</Note>
    </View>
  </>
  const padding = isIOS && { paddingHorizontal: space.md, paddingVertical: space.sm }
  return onPress ? <Pressable onPress={onPress} accessibilityRole="button" collapsable={false}
    accessibilityLabel={groups.memberLabel(person.username)} accessibilityValue={{ text: person.display_name }}
    accessibilityHint={subtitle}
    style={({ pressed }) => [layout.row, padding, { borderRadius: radius.field, backgroundColor: pressed ? colors.pressed : colors.surface }]}>
    {!!actions?.length && <ContextActions items={actions} />}
    {row}<SymbolIcon icon={ChevronRight} symbol="chevron.forward" color={colors.secondary} size={18} />
  </Pressable> : <View style={[layout.row, padding]}>{row}</View>
}

export function Confirmation({ label, detail, onPress, cancel, danger, disabled, cancelRef }: {
  label: string; detail: string; onPress: () => void; cancel: () => void; danger?: boolean; disabled?: boolean
  cancelRef?: Ref<ViewInstance>
}) {
  const { colors } = useTheme()
  return <View style={{
    gap: space.sm, padding: space.md, borderRadius: radius.field, backgroundColor: colors.canvas,
  }}>
    <Note>{detail}</Note>
    <Action label={label} disabled={disabled} danger={danger} onPress={onPress} />
    <Pressable ref={cancelRef} accessibilityRole="button" disabled={disabled} onPress={cancel}
      {...(Platform.OS === 'web' && { dataSet: { sc: 'row' } })}
      style={({ pressed }) => ({ minHeight: target, justifyContent: 'center', alignItems: 'center',
        borderRadius: radius.button, backgroundColor: disabled ? colors.disabled : pressed ? colors.selected : 'transparent' })}>
      <AppText tone={disabled ? 'onDisabled' : 'accent'}>{groups.cancel}</AppText>
    </Pressable>
  </View>
}

export function Option({ icon, symbol, label, onPress, danger, disabled, confirmation, confirmLabel, ref }: {
  label: string; icon: LucideIcon; symbol?: SymbolProps['symbol']; onPress: () => void; danger?: boolean; disabled?: boolean
  confirmation?: string; confirmLabel?: string; ref?: Ref<ViewInstance>
}) {
  const [confirm, setConfirm] = useState(false)
  const focusTarget = useRef<ViewInstance>(null)
  useImperativeHandle(ref, () => focusTarget.current!)
  const restoring = useRef(false)
  const cancel = () => { restoring.current = true; setConfirm(false) }
  useDialogBack(confirm, cancel)
  useLayoutEffect(() => {
    if (Platform.OS === 'web' && (confirm || restoring.current)) focusTarget.current?.focus()
    restoring.current = false
  }, [confirm])
  if (confirm && confirmation) return <Confirmation label={confirmLabel ?? label} detail={confirmation}
    disabled={disabled} danger={danger} cancelRef={focusTarget} cancel={cancel}
    onPress={() => { setConfirm(false); onPress() }} />
  return <ListRow ref={focusTarget} action icon={icon} symbol={symbol} label={label} disabled={disabled} danger={danger}
    onPress={confirmation ? () => setConfirm(true) : onPress} />
}
