import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Monitor, Smartphone, Trash2 } from 'lucide-react-native'
import { useEffect, useRef, useState, type Ref } from 'react'
import { Pressable, View, type ViewInstance } from 'react-native'
import type { Proof } from '../../api/factors'
import { listDevices, revokeDevice, type Device } from '../../api/security'
import { ApiError } from '../../api/transport'
import { isIOS } from '../../platform/apple'
import { useDialogBack, useStepFocus, useStepTrigger } from '../../ui/dialogStep'
import { Action, AppText, ListRow, Loading, Spinner } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { SheetDetail } from '../../ui/Sheet'
import { Label, Note, Section } from '../groups/controls'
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
  const system = ios && device.os === 'iOS' ? undefined : device.os
  const subtitle = [[client, device.version].filter(Boolean).join(' '), system].filter(Boolean).join(' · ')
  const rows = [
    [text.login, localDate(device.created_at)],
    [text.lastActive, localDate(device.last_user_activity_at)],
  ]
  if (!hideNetwork) rows.push([text.ip, device.ip ?? text.unknown], [text.region, device.region ?? text.unknown])
  return <View style={{ gap: space.sm, padding: isIOS ? space.md : 0 }}>
    <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12, marginBottom: 4 }}>
      <View style={{ padding: 10, borderRadius: 22, backgroundColor: colors.sent }}>
        <SymbolIcon icon={Icon} symbol={ios ? 'iphone' : 'desktopcomputer'} size={22} color={colors.text} />
      </View>
      <View style={{ flex: 1, gap: 2 }}>
        <AppText variant="headline">{device.device_name}</AppText>
        <Note>{subtitle}</Note>
      </View>
    </View>
    {rows.map(([key, value]) => <View key={key} style={{ flexDirection: 'row', flexWrap: 'wrap',
      columnGap: 10, justifyContent: 'space-between' }}>
      <AppText variant="callout" tone="secondary">{key}</AppText>
      <AppText selectable variant="callout" style={{ flexShrink: 1, maxWidth: isIOS ? undefined : '100%' }}>{value}</AppText>
    </View>)}
  </View>
}

function EndButton({ label, hint, onPress, disabled, busy, ref }: {
  label: string; hint?: string; onPress: () => void; disabled?: boolean; busy?: boolean
  ref?: Ref<ViewInstance>
}) {
  const { colors } = useTheme()
  if (isIOS) return <ListRow label={label} hint={hint} danger disabled={disabled} busy={busy} onPress={onPress}
    icon={Trash2} symbol="rectangle.portrait.and.arrow.right" />
  return <Pressable ref={ref} accessibilityLabel={label} accessibilityHint={hint} accessibilityRole="button"
    accessibilityState={{ disabled: disabled || busy, busy }} disabled={disabled || busy} onPress={onPress}
    style={({ pressed }) => ({ minHeight: 46, justifyContent: 'center', alignItems: 'center', borderRadius: 12,
      backgroundColor: disabled ? colors.disabled : pressed ? colors.pressed : colors.surface })}>
    {busy ? <Spinner color={colors.danger} /> :
      <AppText tone={disabled ? 'onDisabled' : 'danger'} style={{ textAlign: 'center' }}>{label}</AppText>}
  </Pressable>
}

export function Devices({ sessionId, confirmDevice }: { sessionId: string; confirmDevice?: () => void }) {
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

  const restricted = !!data && !!current && restrictionDelay(current.restricted_until, data.server_time) > 0
  const blocked = restricted || isError
  const cancel = () => setRequest(undefined)
  const trigger = useStepTrigger(!!target)
  const cancelButton = useStepFocus(!!target && !request?.verify && !busy)
  useDialogBack(!!target, () => {
    if (busy) return
    if (request?.verify) setRequest({ target: request.target })
    else cancel()
  })
  useEffect(() => { if (blocked) setRequest(undefined) }, [blocked])
  if (isPending) return <Loading text="Загружаем устройства" />
  const retry = <View style={{ gap: 12 }}>
    <AppText accessibilityRole="alert" tone="danger">{text.refreshFailed}</AppText>
    <Action label={ru.tryAgain} onPress={() => void refetch()} />
  </View>
  if (!data || !current) return retry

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

  const confirmation = target && !blocked && (active || busy) && <View style={{ gap: space.lg }}>
    <Label>{target === 'others' ? text.endAllTitle : text.endOneTitle}</Label>
    {selected && <Section><Details device={selected} /></Section>}
    {!busy && <Note>{target === 'others' ? text.endAll : selected?.client === 'web' ? text.endWeb : text.endIos}</Note>}
    {!busy && (selected?.client === 'ios' || (target === 'others' && others.some(device => device.client === 'ios'))) &&
      <Note>{text.cached}</Note>}
    {request.verify ? <>
      <Note>{text.verify}</Note>
      <Verify action="revoke" target={target === 'others' ? undefined : target} disabled={busy} onConfirm={confirm} />
    </> : <Action label={text.confirm} danger busy={busy} onPress={() => confirm()} />}
    <ListRow ref={cancelButton} action label={text.cancel} disabled={busy} onPress={cancel} />
  </View>
  if (confirmation && !isIOS) return confirmation
  return <View style={{ gap: space.lg }}>
    {confirmation && <SheetDetail title="Завершение сессии" back={cancel}>{confirmation}</SheetDetail>}
    {isError && retry}
    {!!error && <AppText accessibilityRole="alert" tone="danger">{error}</AppText>}
    <Label>{text.current}</Label>
    <Section><Details device={current} /></Section>
    {restricted && current.restricted_until && <Note>{text.wait(unlockTime(current.restricted_until))}</Note>}
    {restricted && <Action label="Подтверждение устройства" onPress={confirmDevice ?? (() => show('factors'))} />}
    {others.length ? <>
      <Label>{text.other}</Label>
      <Section><EndButton label={text.endOthers} disabled={blocked}
        {...trigger('others', () => setRequest({ target: 'others' }))} /></Section>
      {others.map(device => <Section key={device.session_id}>
        <Details device={device} hideNetwork={restricted} />
        {device.restricted_until && restrictionDelay(device.restricted_until, data.server_time) > 0 &&
          <AppText variant="callout" tone="secondary" style={{ padding: space.md }}>{text.limited(unlockTime(device.restricted_until))}</AppText>}
        <EndButton label={text.end} disabled={blocked} {...trigger(device.session_id, () => setRequest({ target: device.session_id }))}
          hint={[device.device_name, device.os, localDate(device.created_at)].filter(Boolean).join(', ')} />
      </Section>)}
    </> : <Note>{text.only}</Note>}
  </View>
}
