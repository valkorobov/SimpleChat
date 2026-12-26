import { useQueryClient } from '@tanstack/react-query'
import { Fingerprint, KeyRound, Pencil, RefreshCw, ShieldAlert, ShieldCheck, Smartphone, Trash2 } from 'lucide-react-native'
import { useEffect, useRef, useState, type RefObject } from 'react'
import { Keyboard, Platform, View, type ScrollViewInstance } from 'react-native'
import { isIOS } from '../../platform/apple'
import { changeFactors, registerKey, type FactorAction, type FactorKey, type Factors, type Options,
  type Proof } from '../../api/factors'
import { ApiError } from '../../api/transport'
import { getPasskeyNotice } from '../../platform/passkeys'
import { useDialogBack, useStepFocus, useStepTrigger } from '../../ui/dialogStep'
import { Action, ListRow, StatusText } from '../../ui/controls'
import { useFormScroll } from '../../ui/FormScroll'
import { space } from '../../ui/metrics'
import { SheetDetail } from '../../ui/Sheet'
import { SettingsGroup } from '../settings/Group'
import type { SecuritySection } from '../settings/pages'
import { Enrollment as Authenticator } from './Enrollment'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { access } from '../accessStrings'
import { Approvals } from '../approvals'
import { useChats } from '../chatContext'
import { localDate, unlockTime } from '../devices/strings'
import { ErrorText, Label, LoadState, Note, Option } from '../groups/controls'
import { Field, useFactors, Verify } from './Verify'
import { errors, factors as s, factorError } from './strings'

type Selection = { action: FactorAction; key?: FactorKey }
type Enrollment = { challenge: Options } | { secret: string; challenge_id: string }
type Scroll = RefObject<ScrollViewInstance | null> | undefined

// The same modal hosts the list, identity check, QR and key prompts. Avoid
// carrying the old scroll position and a number-pad over to the next step.
function usePageStart(scroll: Scroll, page: Selection | Enrollment | undefined) {
  useEffect(() => {
    if (Platform.OS === 'web') return
    if (Platform.OS === 'ios') Keyboard.dismiss()
    scroll?.current?.scrollTo({ y: 0, animated: false })
  }, [scroll, page])
}

function Edit({ data, selection, cancel, done, scroll }: {
  data: Factors; selection: Selection; cancel: () => void; done: () => void; scroll: Scroll
}) {
  const { session: { profile, session_id: id } } = useChats()
  const passkeyNotice = getPasskeyNotice()
  const { action, key } = selection
  const [name, setName] = useState(key?.name ?? '')
  const [password, setPassword] = useState('')
  const [code, setCode] = useState('')
  const [enrollment, setEnrollment] = useState<Enrollment>()
  const form = useFormScroll()
  usePageStart(scroll ?? form?.view, enrollment)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const step = useStepFocus(enrollment ? 'enroll' : 'verify')
  useDialogBack(true, () => {
    if (busy) return
    if (!enrollment) return cancel()
    setEnrollment(undefined)
    setCode('')
    setError('')
  })
  const active = useRef(true)
  useEffect(() => {
    active.current = true
    return () => { active.current = false }
  }, [])
  const totp = action === 'totp_start'
  const replace = totp && data.totp_enabled
  const device = action === 'device_start'
  const newKey = action === 'key_start' || device
  const named = newKey || action === 'key_rename'
  const newPassword = action === 'password_enable' || action === 'password_change'
  const needCode = action === 'password_enable' && data.totp_enabled
  const rotating = replace || action === 'totp_remove' || action === 'password_disable' ||
    action === 'key_remove' || newPassword
  const length = Array.from(password).length
  const invalidPassword = newPassword && (length < 12 || length > 128)
  const disabled = invalidPassword || (named && !name.trim()) || (needCode && code.length !== 6)

  async function submit(proof: Proof) {
    const result = await changeFactors(id, {
      action, target: key?.id, proof, name: action === 'key_rename' ? name.trim() : undefined,
      new_password: newPassword ? password : undefined, code: needCode ? code : undefined,
    })
    if (!active.current) return
    if (totp) {
      if (!result.secret || !result.challenge_id) throw new ApiError(0, 'invalid_challenge')
      setEnrollment({ secret: result.secret, challenge_id: result.challenge_id })
    } else if (newKey) {
      if (!result.options) throw new ApiError(0, 'invalid_challenge')
      setEnrollment({ challenge: result.options })
    } else done()
  }

  async function finish() {
    if (busy || !enrollment || ('secret' in enrollment && code.length !== 6)) return
    setBusy(true)
    setError('')
    try {
      if ('challenge' in enrollment) await registerKey(id, enrollment.challenge, name.trim(), device)
      else await changeFactors(id, { action: 'totp_finish', proof: { challenge_id: enrollment.challenge_id, totp: code } })
      if (active.current) done()
    } catch (reason) {
      if (reason instanceof ApiError && reason.code === 'invalid_challenge') setEnrollment(undefined)
      setError(factorError(reason))
      setCode('')
    } finally { setBusy(false) }
  }

  return <View ref={step} style={{ gap: 14 }}>
    {!isIOS && <Label>{replace ? s.replace : s[action]}</Label>}
    {key && <Note>{key.name}</Note>}
    {rotating && <Note>{s.rotate}</Note>}
    {device && <Note>{s.trusted}</Note>}
    {newKey && passkeyNotice && <Note>{errors[passkeyNotice]}</Note>}
    {action === 'password_disable' && <>
      <Note>{s.onlyKey}</Note>
      {data.totp_enabled && <Note>{s.warning}</Note>}
    </>}
    {replace && <Note>{s.keepOld}</Note>}
    {!enrollment ? <>
      {named && <Field label={s.name} value={name} set={setName} />}
      {newPassword && <>
        <Field label={s.next} value={password} set={setPassword} type="new-password" />
        {invalidPassword && <Note>{access.invalid_password}</Note>}
      </>}
      {needCode && <Field label={s.oldCode} type="code" value={code} set={setCode} />}
      <Verify action={action} target={key?.id} onConfirm={submit} disabled={disabled} />
    </> : 'secret' in enrollment ? <>
      <Note>{s.enroll}</Note>
      <Authenticator secret={enrollment.secret} uri={'otpauth://totp/SimpleChat%3A' + profile.account_id +
        '?secret=' + encodeURIComponent(enrollment.secret) + '&issuer=SimpleChat&digits=6&period=30'} />
      <Field label={s.code} type="code" value={code} set={setCode} disabled={busy} onSubmit={finish} />
      <Action confirmation label={s.setup} disabled={code.length !== 6} onPress={finish} busy={busy} />
    </> : <>
      <Note>{name.trim()}</Note>
      <Action label={device ? s.trust : s.register} busy={busy} onPress={finish} />
    </>}
    {!!error && <ErrorText text={error} />}
    {!isIOS && <Action label={s.cancel} onPress={cancel} disabled={busy} />}
  </View>
}

export function SecuritySettings({ scroll, section, open }: {
  scroll?: Scroll; section?: SecuritySection; open?: (section: SecuritySection) => void
}) {
  const { session: { session_id: id }, show } = useChats()
  const { colors } = useTheme()
  const client = useQueryClient()
  const { data, isPending, isFetching, isError, refetch } = useFactors()
  const [selection, select] = useState<Selection>()
  const trigger = useStepTrigger(!!selection)
  usePageStart(scroll, selection)
  const [saved, setSaved] = useState(false)
  const until = data?.restricted_until
  const staleKey = selection?.key && !data?.keys.some(key => key.id === selection.key?.id)
  useEffect(() => { if (until || staleKey) select(undefined) }, [until, staleKey])
  if (!data) return <LoadState loading="Загружаем способы входа" pending={isPending} retry={refetch} />
  const passkeyNotice = getPasskeyNotice()
  const restricted = !!until
  const loginKeys = data.keys.filter(key => !key.trusted)
  const devices = data.keys.filter(key => key.trusted)
  function edit(action: FactorAction, key?: FactorKey) {
    return trigger(action + (key?.id ?? ''), () => {
      setSaved(false)
      select({ action, key })
    })
  }
  function done() {
    select(undefined)
    setSaved(true)
    for (const resource of ['factors', 'devices', 'security']) {
      void client.invalidateQueries({ queryKey: [resource, id] })
    }
  }
  const cancel = () => select(undefined)
  const editor = selection && !restricted && !staleKey && <Edit data={data} selection={selection} scroll={scroll}
    cancel={cancel} done={done} />
  if (editor && !open) return editor
  const password = data.password_enabled
  function keyRow(key: FactorKey) {
    const last = !key.trusted && !password && loginKeys.length === 1
    return <View key={key.id} style={{ gap: 4, padding: 12, borderRadius: 12, backgroundColor: isIOS ? colors.surface : colors.canvas }}>
      <Label>{key.name}</Label>
      <Note>{s.created(localDate(key.created_at))}</Note>
      <Note>{key.last_used_at ? s.lastUse(localDate(key.last_used_at)) : s.notUsed}</Note>
      <Option icon={Pencil} symbol="pencil" label={s.key_rename} disabled={restricted} {...edit('key_rename', key)} />
      {last ? <Note>{s.lastKey}</Note> :
        <Option icon={Trash2} symbol="trash" label={s.key_remove} danger disabled={restricted} {...edit('key_remove', key)} />}
    </View>
  }
  const restriction = until && <View style={{ gap: space.sm }}>
    <Note>{s.wait(unlockTime(until))}</Note>
    <Note>{devices.length ? s.earlier : s.elsewhere}</Note>
    {isError && <ErrorText text={ru.network} />}
    <Option label={s.refresh} icon={RefreshCw} symbol="arrow.clockwise" disabled={isFetching} onPress={() => void refetch()} />
  </View>
  if (open) {
    const totpStatus = data.totp_enabled ? password ? s.totpOn : s.dormant : s.totpOff
    const passwordReason = password ? !loginKeys.length ? s.addKey : !data.codes_ready ? s.needCodes : undefined : undefined
    const title = selection?.action === 'totp_start' && data.totp_enabled ? s.replace : selection && s[selection.action]
    const trusted = section === 'trusted'
    const keys = trusted ? devices : loginKeys
    return <View style={{ gap: space.xl }}>
      {editor && title && <SheetDetail title={title} back={cancel}>{editor}</SheetDetail>}
      {saved && <StatusText tone="accent">{s.verified}</StatusText>}
      {restriction}
      {section ? <>
        {trusted && <Approvals factors={data} restricted={restricted} />}
        <Note>{trusted ? s.trusted : s.loginKey}</Note>
        {keys.map(keyRow)}
        <SettingsGroup note={passkeyNotice ? errors[passkeyNotice] : undefined}>
          <Option icon={trusted ? KeyRound : Fingerprint} symbol={trusted ? 'key' : 'person.badge.key'}
            label={trusted ? s.device_start : s.key_start} disabled={restricted || !!passkeyNotice}
            {...edit(trusted ? 'device_start' : 'key_start')} />
        </SettingsGroup>
      </> : <>
        <SettingsGroup title="Способы входа">
          <ListRow label={s.keys} icon={Fingerprint} symbol="person.badge.key" disclosure
            value={loginKeys.length ? String(loginKeys.length) : 'Нет'} onPress={() => open('loginKeys')} />
          <ListRow label={s.devices} icon={KeyRound} symbol="checkmark.shield" disclosure
            value={devices.length ? String(devices.length) : 'Нет'} onPress={() => open('trusted')} />
        </SettingsGroup>
        <SettingsGroup title={s.totp} note={password ? totpStatus : s.passwordNeeded}>
          {password && <Option label={data.totp_enabled ? s.replace : s.totp_start} icon={Smartphone}
            symbol="number.square" disabled={restricted} {...edit('totp_start')} />}
          {password && data.totp_enabled && <Option label={s.totp_remove} icon={Trash2} symbol="trash" danger
            disabled={restricted} {...edit('totp_remove')} />}
        </SettingsGroup>
        <SettingsGroup title={s.passwordTitle} note={[password ? s.passwordOn : s.passwordOff, passwordReason].filter(Boolean).join(' ')}>
          {password && <Option label={s.password_change} icon={KeyRound} symbol="lock.rotation"
            disabled={restricted} {...edit('password_change')} />}
          {!passwordReason && <Option label={password ? s.password_disable : s.password_enable} icon={KeyRound}
            symbol="lock" danger={password} disabled={restricted}
            {...edit(password ? 'password_disable' : 'password_enable')} />}
        </SettingsGroup>
        <SettingsGroup>
          <ListRow icon={ShieldCheck} symbol="lifepreserver" label={ru.recovery} disclosure
            subtitle={data.codes_ready ? s.codes : 'Контакты и резервные коды'} onPress={() => show('recovery')} />
          <ListRow icon={ShieldAlert} symbol="exclamationmark.shield" label={ru.emergency} danger
            disclosure onPress={() => show('emergency')} />
        </SettingsGroup>
      </>}
    </View>
  }
  return <View style={{ gap: 12 }}>
    {saved && <StatusText tone="accent">{s.verified}</StatusText>}
    {restriction}
    {restricted && <Approvals factors={data} restricted />}
    <Label>{s.totp}</Label>
    <Note>{data.totp_enabled ? password ? s.totpOn : s.dormant : s.totpOff}</Note>
    {password ? <>
      <Option label={data.totp_enabled ? s.replace : s.totp_start} icon={Smartphone} disabled={restricted}
        {...edit('totp_start')} />
      {data.totp_enabled && <Option label={s.totp_remove} icon={Trash2} danger disabled={restricted}
        {...edit('totp_remove')} />}
    </> : <Note>{s.passwordNeeded}</Note>}
    <Label>{s.keys}</Label>
    <Note>{s.loginKey}</Note>
    {passkeyNotice && <Note>{errors[passkeyNotice]}</Note>}
    {loginKeys.map(keyRow)}
    <Option label={s.key_start} icon={Fingerprint} disabled={restricted} {...edit('key_start')} />
    <Label>{s.passwordTitle}</Label>
    <Note>{password ? s.passwordOn : s.passwordOff}</Note>
    {password && <Option label={s.password_change} icon={KeyRound} disabled={restricted} {...edit('password_change')} />}
    {password && !loginKeys.length ? <Note>{s.addKey}</Note> : password && !data.codes_ready ? <Note>{s.needCodes}</Note> :
      <Option label={password ? s.password_disable : s.password_enable} icon={KeyRound} danger={password}
        disabled={restricted} {...edit(password ? 'password_disable' : 'password_enable')} />}
    {!restricted && <Approvals factors={data} restricted={false} />}
    <Option icon={ShieldAlert} label="Мой аккаунт взломан" danger onPress={() => show('emergency')} />
    <Label>{s.devices}</Label>
    <Note>{s.trusted}</Note>
    {devices.map(keyRow)}
    <Option label={s.device_start} icon={KeyRound} disabled={restricted} {...edit('device_start')} />
    <Label>{ru.recovery}</Label>
    <Note>{data.codes_ready ? s.codes : s.needCodes}</Note>
    <Option label={ru.recovery} icon={ShieldCheck} onPress={() => show('recovery')} />
  </View>
}
