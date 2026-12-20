import { useQuery } from '@tanstack/react-query'
import { ChevronRight, LogIn, LogOut, ShieldAlert, ShieldCheck, UserPlus } from 'lucide-react-native'
import { useCallback, useState } from 'react'
import { ActivityIndicator, Pressable, Text, View, type TextInstance } from 'react-native'
import { getSecurityEvent, type SecurityEvent } from '../../api/security'
import { ApiError } from '../../api/transport'
import { isIPhone } from '../../platform/iphone'
import { Action, AppText } from '../../ui/controls'
import { SymbolIcon } from '../../ui/platform'
import { Section } from '../groups/controls'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { useEvents } from './queries'
import { explanationFor, security, titleFor, when } from './strings'

type ItemProps = {
  event: SecurityEvent
  onPress: () => void
  expanded?: boolean
  track?: (seq: string, node: TextInstance | null) => void
}

export function EventButton({ event, onPress, expanded, track }: ItemProps) {
  const { colors } = useTheme()
  const ref = useCallback((node: TextInstance | null) => track?.(String(event.id), node), [event.id, track])
  const warning = ['login_failed', 'refresh_reuse', 'suspicious', 'approval_requested', 'emergency'].includes(event.kind)
  const Icon = warning ? ShieldAlert : event.kind === 'login' ? LogIn
    : event.kind === 'registration' ? UserPlus : event.kind === 'logout' || event.kind === 'session_revoked' ? LogOut : ShieldCheck
  const text = titleFor(event)
  const date = when(event)
  return <Pressable onPress={onPress} accessibilityRole="button"
    accessibilityLabel={[text, event.device_name, date].join(', ')}
    accessibilityHint={security.details} accessibilityState={expanded === undefined ? {} : { expanded }}
    style={({ pressed }) => ({
      flexDirection: 'row', alignItems: 'center', gap: 12, borderRadius: 16,
      backgroundColor: pressed ? colors.reaction : colors.surface,
      paddingVertical: 12, paddingHorizontal: track ? 16 : isIPhone ? 12 : 4,
    })}>
    <SymbolIcon icon={Icon} symbol={warning ? 'exclamationmark.shield' : event.kind === 'login' ? 'arrow.right.to.line'
      : event.kind === 'registration' ? 'person.badge.plus' : Icon === LogOut ? 'rectangle.portrait.and.arrow.right' : 'checkmark.shield'}
      color={warning ? colors.danger : colors.accent} size={22} />
    <View style={{ flex: 1, gap: 4 }}>
      <Text ref={ref} style={{ color: colors.text, fontSize: 16, lineHeight: 22, fontWeight: '600' }}>
        {text}
      </Text>
      <Text style={{ color: colors.secondary, fontSize: 15 }}>{event.device_name}</Text>
      <Text style={{ color: colors.secondary, fontSize: 13, lineHeight: 18 }}>{date}</Text>
    </View>
    {isIPhone ? <SymbolIcon icon={ChevronRight} symbol="chevron.forward" color={colors.secondary} size={17} /> :
      <ChevronRight color={colors.secondary} size={18} style={{ transform: [{ rotate: expanded ? '90deg' : '0deg' }] }} />}
  </Pressable>
}

export function Status({ loading, error, retry }: { loading: boolean; error: unknown; retry: () => void }) {
  const { colors } = useTheme()
  if (loading) return <ActivityIndicator accessibilityLabel={ru.loading} color={colors.accent} style={{ padding: 16 }} />
  if (!error) return null
  const message = error instanceof ApiError && error.status === 429 ? ru.slowDown : ru.network
  return <View style={{ padding: 16, gap: 12 }}>
    <Text accessibilityRole="alert" style={{ color: colors.danger, fontSize: 16 }}>{message}</Text>
    <Action label={ru.tryAgain} onPress={retry} />
  </View>
}

export function MoreEvents({ feed }: { feed: ReturnType<typeof useEvents> }) {
  const { colors } = useTheme()
  if (!feed.hasNextPage) return null
  return <Pressable disabled={feed.isFetching} onPress={() => void feed.fetchNextPage({ cancelRefetch: false })}
    accessibilityRole="button" accessibilityLabel={security.earlier}
    style={{ minHeight: 48, alignItems: 'center', justifyContent: 'center' }}>
    {feed.isFetchingNextPage ? <ActivityIndicator color={colors.accent} /> :
      <Text style={{ color: colors.accent, fontSize: 16, fontWeight: '600' }}>{security.earlier}</Text>}
  </Pressable>
}

// Fetch network metadata only after a deliberate action. Discard it when the detail closes.
export function SecurityDetail({ eventId, inline = false, inJournal = false }: {
  eventId: number; inline?: boolean; inJournal?: boolean
}) {
  const { colors } = useTheme()
  const { session: { session_id: sessionId }, show } = useChats()
  const { data: event, error, isPending, refetch } = useQuery({
    queryKey: ['security', sessionId, 'detail', eventId],
    queryFn: async ({ signal }) => {
      try {
        return await getSecurityEvent(sessionId, eventId, signal)
      } catch (reason) {
        if (reason instanceof ApiError && reason.status === 404) return null
        throw reason
      }
    },
    gcTime: 0, retry: false,
  })
  if (error || isPending) return <Status loading={isPending} error={error} retry={refetch} />
  if (!event) return <Text style={{ color: colors.secondary, fontSize: 16 }}>{security.unavailable}</Text>
  const explanation = explanationFor(event)
  const details = [
    [security.os, event.os], [security.version, event.version],
    [security.ip, event.ip ?? security.unknown], [security.region, event.region ?? security.unknown],
  ]
  return <View style={{ gap: 12, paddingBottom: 8 }}>
    {!inline && <View style={{ gap: 4 }}>
      <Text style={{ fontSize: 18, fontWeight: '600', color: colors.text }}>{titleFor(event)}</Text>
      <Text style={{ fontSize: 16, color: colors.text }}>{event.device_name}</Text>
      <Text style={{ fontSize: 14, color: colors.secondary }}>{when(event)}</Text>
    </View>}
    <View style={{ gap: 12, padding: 16, borderRadius: 16, backgroundColor: isIPhone ? colors.surface : colors.canvas }}>
      {details.map(([label, value]) => value && <View key={label} style={{ gap: 4 }}>
        <Text style={{ color: colors.secondary, fontSize: 13 }}>{label}</Text>
        <Text selectable style={{ color: colors.text, fontSize: 16 }}>{value}</Text>
      </View>)}
    </View>
    {explanation && <Text style={{ color: colors.secondary, fontSize: 16, lineHeight: 22 }}>{explanation}</Text>}
    {(event.kind.startsWith('approval_') || event.kind === 'factors_changed') &&
      <Action label={ru.factors} onPress={() => show('factors')} />}
    {event.kind.startsWith('recovery_') && <Action label={ru.recovery} onPress={() => show('recovery')} />}
    {(event.kind === 'emergency' || event.kind === 'suspicious') &&
      <Action label={ru.emergency} onPress={() => show('emergency')} />}
    <Action label={security.devices} onPress={() => show('devices')} />
    {!inline && !inJournal && <Pressable onPress={() => show('journal')} accessibilityRole="button"
      style={{ minHeight: 44, alignItems: 'center', justifyContent: 'center' }}>
      <Text style={{ fontSize: 16, color: colors.accent, fontWeight: '600' }}>{security.journal}</Text>
    </Pressable>}
  </View>
}

export function SecurityJournal() {
  const { colors } = useTheme()
  const { show } = useChats()
  const [selected, select] = useState<number>()
  const feed = useEvents(false)
  if (isIPhone) return <View style={{ gap: 12 }}>
    <AppText tone="secondary" variant="callout">{security.history}</AppText>
    <Status loading={feed.isPending} error={feed.error} retry={feed.refetch} />
    {feed.isSuccess && !feed.rows.length && <AppText tone="secondary">{security.empty}</AppText>}
    {feed.rows.length > 0 && <Section>
      {feed.rows.map((event, index) => <View key={event.id} style={{ borderTopWidth: index ? 1 : 0, borderColor: colors.divider }}>
        <EventButton event={event} onPress={() => show({ eventId: event.id })} />
      </View>)}
      <MoreEvents feed={feed} />
    </Section>}
  </View>
  return <View style={{ gap: 4 }}>
    <Text style={{ color: colors.secondary, fontSize: 15, marginBottom: 8 }}>{security.history}</Text>
    <Status loading={feed.isPending} error={feed.error} retry={feed.refetch} />
    {feed.isSuccess && !feed.rows.length && <Text style={{ color: colors.secondary }}>{security.empty}</Text>}
    {feed.rows.map(event => <View key={event.id} style={{ borderTopWidth: 1, borderColor: colors.divider }}>
      <EventButton event={event} expanded={selected === event.id}
        onPress={() => select(id => id === event.id ? undefined : event.id)} />
      {selected === event.id && <SecurityDetail inline eventId={event.id} />}
    </View>)}
    <MoreEvents feed={feed} />
  </View>
}
