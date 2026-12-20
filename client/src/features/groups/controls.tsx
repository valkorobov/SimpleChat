import { ChevronRight, type LucideIcon } from 'lucide-react-native'
import { useEffect, useRef, useState, type ReactNode } from 'react'
import { ActivityIndicator, Pressable, Text, View } from 'react-native'
import type { Profile } from '../../api/chat'
import { Avatar } from '../../ui/Avatar'
import { Action } from '../../ui/controls'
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
  return { busy, run, feedback: error ? <ErrorText text={error} /> : null }
}

export function ErrorText({ text }: { text: string }) {
  const { colors } = useTheme()
  return <Text accessibilityRole="alert" style={{ fontSize: 16, color: colors.danger }}>{text}</Text>
}

export function Note({ children }: { children: ReactNode }) {
  const { colors } = useTheme()
  return <Text style={{ color: colors.secondary, fontSize: 15, lineHeight: 21 }}>{children}</Text>
}

export function Label({ children }: { children: ReactNode }) {
  const { colors } = useTheme()
  return <Text accessibilityRole="header" style={{ fontSize: 16, fontWeight: '600', color: colors.text }}>
    {children}
  </Text>
}

export function LoadState({ pending, retry }: { pending: boolean; retry: () => void }) {
  const { colors } = useTheme()
  return pending ? <ActivityIndicator color={colors.accent} /> : <>
    <ErrorText text={groups.loadFailed} />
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
      <Text style={{ color: colors.text, fontSize: 16, fontWeight: '600' }}>{person.display_name}</Text>
      <Note>@{person.username}{subtitle ? ' · ' + subtitle : ''}</Note>
    </View>
  </>
  const style = { flexDirection: 'row', alignItems: 'center', gap: 12, minHeight: 48 } as const
  return onPress ? <Pressable onPress={onPress} accessibilityRole="button"
    accessibilityLabel={groups.memberLabel(person.username)} accessibilityHint={subtitle}
    style={({ pressed }) => [style, { borderRadius: 12, backgroundColor: pressed ? colors.sent : colors.surface }]}>
    {row}<ChevronRight color={colors.secondary} size={18} />
  </Pressable> : <View style={style}>{row}</View>
}

export function Option({ icon: Icon, label, onPress, danger, disabled, confirmation, confirmLabel }: {
  label: string; icon: LucideIcon; onPress: () => void; danger?: boolean; disabled?: boolean
  confirmation?: string; confirmLabel?: string
}) {
  const { colors } = useTheme()
  const [confirm, setConfirm] = useState(false)
  const color = danger ? colors.danger : colors.accent
  if (confirm && confirmation) return <View style={{ gap: 8, padding: 12, borderRadius: 12, backgroundColor: colors.canvas }}>
    <Note>{confirmation}</Note>
    <Action label={confirmLabel ?? label} disabled={disabled} onPress={() => {
      setConfirm(false)
      onPress()
    }} />
    <Pressable accessibilityRole="button" onPress={() => setConfirm(false)}
      style={{ minHeight: 44, justifyContent: 'center', alignItems: 'center' }}>
      <Text style={{ fontSize: 16, color: colors.accent }}>{groups.cancel}</Text>
    </Pressable>
  </View>
  return <Pressable accessibilityRole="button" accessibilityLabel={label} disabled={disabled}
    onPress={confirmation ? () => setConfirm(true) : onPress}
    style={({ pressed }) => ({ flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 8,
      minHeight: 46, borderRadius: 12, backgroundColor: pressed ? colors.sent : colors.surface,
      opacity: disabled ? .55 : 1 })}>
    <Icon color={color} size={20} />
    <Text style={{ flex: 1, color, fontSize: 16, fontWeight: '500' }}>{label}</Text>
  </Pressable>
}
