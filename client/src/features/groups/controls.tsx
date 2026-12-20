import { ChevronRight, type LucideIcon } from 'lucide-react-native'
import { useEffect, useRef, useState, type ReactNode } from 'react'
import { ActivityIndicator, Pressable, View } from 'react-native'
import type { Profile } from '../../api/chat'
import { Avatar } from '../../ui/Avatar'
import { Action, AppText, ListRow, Notice } from '../../ui/controls'
import { layout, radius, space, target } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import type { SymbolProps } from '../../ui/platformTypes'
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

export function LoadState({ pending, retry }: { pending: boolean; retry: () => void }) {
  const { colors } = useTheme()
  return pending ? <ActivityIndicator color={colors.accent} /> : <>
    <Notice text={groups.loadFailed} />
    <Action label={ru.tryAgain} onPress={retry} />
  </>
}

export function Person({ person, subtitle, onPress }: {
  person: Profile & { avatar_id?: string | null }; subtitle?: string; onPress?: () => void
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
  return onPress ? <Pressable onPress={onPress} accessibilityRole="button"
    accessibilityLabel={groups.memberLabel(person.username)} accessibilityHint={subtitle}
    style={({ pressed }) => [layout.row, { borderRadius: radius.field, backgroundColor: pressed ? colors.pressed : colors.surface }]}>
    {row}<SymbolIcon icon={ChevronRight} symbol="chevron.forward" color={colors.secondary} size={18} />
  </Pressable> : <View style={layout.row}>{row}</View>
}

export function Option({ icon, symbol, label, onPress, danger, disabled, confirmation, confirmLabel }: {
  label: string; icon: LucideIcon; symbol?: SymbolProps['symbol']; onPress: () => void; danger?: boolean; disabled?: boolean
  confirmation?: string; confirmLabel?: string
}) {
  const { colors } = useTheme()
  const [confirm, setConfirm] = useState(false)
  if (confirm && confirmation) return <View style={{
    gap: space.sm, padding: space.md, borderRadius: radius.field, backgroundColor: colors.canvas,
  }}>
    <Note>{confirmation}</Note>
    <Action label={confirmLabel ?? label} disabled={disabled} danger={danger} onPress={() => {
      setConfirm(false)
      onPress()
    }} />
    <Pressable accessibilityRole="button" onPress={() => setConfirm(false)}
      style={{ minHeight: target, justifyContent: 'center', alignItems: 'center' }}>
      <AppText tone="accent">{groups.cancel}</AppText>
    </Pressable>
  </View>
  return <ListRow action icon={icon} symbol={symbol} label={label} disabled={disabled} danger={danger}
    onPress={confirmation ? () => setConfirm(true) : onPress} />
}
