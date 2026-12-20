import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Monitor, Smartphone } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { ActivityIndicator, Pressable, Text, View } from 'react-native'
import type { Proof } from '../../api/factors'
import { listDevices, revokeDevice, type Device } from '../../api/security'
import { ApiError } from '../../api/transport'
import { Action } from '../../ui/controls'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { Verify } from '../factors/Verify'
import { nextRestrictionCheck, restrictionDelay } from './restrictions'
import { deviceText as text, localDate, unlockTime } from './strings'

function Details({ device, hideNetwork = false }: { device: Device; hideNetwork?: boolean }) {
  const { colors } = useTheme()
  const ios = device.client === 'ios'
  const Icon = ios ? Smartphone : Monitor
  const client = ios ? text.ios : text.browser
  const subtitle = [[client, device.version].filter(Boolean).join(' '), device.os].filter(Boolean).join(' · ')
  const rows = [
    [text.login, localDate(device.created_at)],
    [text.lastActive, localDate(device.last_user_activity_at)],
  ]
  if (!hideNetwork) rows.push([text.ip, device.ip ?? text.unknown], [text.region, device.region ?? text.unknown])
  return <View style={{ gap: 6 }}>
    <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12, marginBottom: 4 }}>
      <View style={{ padding: 10, borderRadius: 22, backgroundColor: colors.sent }}>
        <Icon size={22} color={colors.accent} />
      </View>
      <View style={{ flex: 1, gap: 2 }}>
        <Text style={{ color: colors.text, fontSize: 17, fontWeight: '600' }}>{device.device_name}</Text>
        <Text style={{ color: colors.secondary, fontSize: 14 }}>{subtitle}</Text>
      </View>
    </View>
    {rows.map(([key, value]) => <View key={key} style={{ flexDirection: 'row', flexWrap: 'wrap',
      columnGap: 10, justifyContent: 'space-between' }}>
      <Text style={{ color: colors.secondary, fontSize: 14 }}>{key}</Text>
      <Text selectable style={{ color: colors.text, fontSize: 14 }}>{value}</Text>
    </View>)}
  </View>
}

function EndButton({ label, hint, onPress, disabled, busy }: {
  label: string; hint?: string; onPress: () => void; disabled?: boolean; busy?: boolean
}) {
  const { colors } = useTheme()
  return <Pressable accessibilityLabel={label} accessibilityHint={hint} accessibilityRole="button"
    accessibilityState={{ disabled: disabled || busy, busy }} disabled={disabled || busy} onPress={onPress}
    style={({ pressed }) => ({ minHeight: 46, justifyContent: 'center', alignItems: 'center', borderRadius: 12,
      backgroundColor: pressed ? colors.reaction : colors.surface, opacity: disabled ? .6 : 1 })}>
    {busy ? <ActivityIndicator color={colors.danger} /> :
      <Text style={{ color: colors.danger, fontSize: 16, fontWeight: '600', textAlign: 'center' }}>{label}</Text>}
  </Pressable>
}

export function Devices({ sessionId }: { sessionId: string }) {
  const { colors } = useTheme()
  const { show } = useChats()
  const client = useQueryClient()
  const { data, isPending, isError, refetch } = useQuery({
    queryKey: ['devices', sessionId], queryFn: ({ signal }) => listDevices(sessionId, signal),
    retry: false, gcTime: 0, networkMode: 'always',
  })
  const [request, setRequest] = useState<{ target: string; verify?: boolean }>()
  const target = request?.target
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const submitting = useRef(false)
  const current = data?.items.find(item => item.is_current && item.session_id === sessionId)
  const others = data?.items.filter(item => !item.is_current && item.session_id !== sessionId) ?? []
  const selected = others.find(item => item.session_id === target)
  const active = target === 'others' ? others.length > 0 : !!selected

  useEffect(() => {
    // Another device may already have ended this session while the dialog was open.
    if (target && !busy && !active) {
      setRequest(undefined)
      setError(text.expired)
    }
  }, [target, busy, active])

  useEffect(() => {
    if (!data) return
    const delay = nextRestrictionCheck(data.items.map(item => item.restricted_until), data.server_time)
    if (delay === undefined) return
    const timer = setTimeout(() => void refetch(), delay + 50)
    return () => clearTimeout(timer)
  }, [data, refetch])

  if (isPending) return <ActivityIndicator color={colors.accent} />
  const retry = <View style={{ gap: 12 }}>
    <Text accessibilityRole="alert" style={{ color: colors.danger, fontSize: 16 }}>{text.refreshFailed}</Text>
    <Action label={ru.tryAgain} onPress={() => void refetch()} />
  </View>
  if (!data || !current) return retry
  const restricted = restrictionDelay(current.restricted_until, data.server_time) > 0
  const blocked = restricted || isError

  async function confirm(proof?: Proof) {
    if (!target || !active || blocked || submitting.current) return
    submitting.current = true
    setBusy(true)
    setError('')
    let keepOpen = false
    try {
      await revokeDevice(sessionId, target, proof)
    } catch (reason) {
      const code = reason instanceof ApiError ? reason.code : undefined
      if (!proof && code === 'reauth_required') {
        keepOpen = true
        setRequest({ target, verify: true })
        return
      }
      if (proof && code !== 'session_restricted' && code !== 'session_not_found') {
        keepOpen = true
        throw reason // Verify displays the error and clears the credentials for another attempt.
      }
      setError(code === 'session_restricted' ? text.denied : code === 'session_not_found' ? text.expired
        : reason instanceof ApiError && reason.status === 429 ? ru.slowDown : ru.network)
    } finally {
      // An interrupted response may still correspond to a committed revocation.
      void client.invalidateQueries({ queryKey: ['security', sessionId] })
      await client.invalidateQueries({ queryKey: ['devices', sessionId] })
      if (!keepOpen) setRequest(undefined)
      submitting.current = false
      setBusy(false)
    }
  }

  const title = { color: colors.text, fontSize: 16, fontWeight: '600' } as const
  const note = { color: colors.secondary, fontSize: 15, lineHeight: 21 }
  if (target && !blocked && (active || busy)) return <View style={{ gap: 16 }}>
    <Text accessibilityRole="header" style={title}>{target === 'others' ? text.endAllTitle : text.endOneTitle}</Text>
    {selected && <Details device={selected} />}
    {!busy && <Text style={note}>{target === 'others' ? text.endAll : selected?.client === 'web' ? text.endWeb : text.endIos}</Text>}
    {request.verify ? <>
      <Text style={note}>{text.verify}</Text>
      <Verify action="revoke" target={target === 'others' ? undefined : target} disabled={busy} onConfirm={confirm} />
    </> : <EndButton label={text.confirm} busy={busy} onPress={() => confirm()} />}
    <Action label={text.cancel} disabled={busy} onPress={() => setRequest(undefined)} />
  </View>
  return <View style={{ gap: 14 }}>
    {isError && retry}
    {!!error && <Text accessibilityRole="alert" style={{ color: colors.danger, fontSize: 16 }}>{error}</Text>}
    <Text accessibilityRole="header" style={title}>{text.current}</Text>
    <Details device={current} />
    {restricted && current.restricted_until && <Text style={{ ...note, backgroundColor: colors.canvas,
      padding: 12, borderRadius: 12 }}>{text.wait(unlockTime(current.restricted_until))}</Text>}
    {restricted && <Action label="Подтверждение устройства" onPress={() => show('factors')} />}
    {others.length ? <>
      <Text accessibilityRole="header" style={{ ...title, marginTop: 6 }}>{text.other}</Text>
      <EndButton label={text.endOthers} disabled={blocked} onPress={() => setRequest({ target: 'others' })} />
      {others.map(device => <View key={device.session_id} style={{ gap: 8, paddingTop: 14,
        borderTopColor: colors.divider, borderTopWidth: 1 }}>
        <Details device={device} hideNetwork={restricted} />
        {device.restricted_until && restrictionDelay(device.restricted_until, data.server_time) > 0 &&
          <Text style={note}>{text.limited(unlockTime(device.restricted_until))}</Text>}
        <EndButton label={text.end} disabled={blocked} onPress={() => setRequest({ target: device.session_id })}
          hint={[device.device_name, device.os, localDate(device.created_at)].filter(Boolean).join(', ')} />
      </View>)}
    </> : <Text style={note}>{text.only}</Text>}
  </View>
}
