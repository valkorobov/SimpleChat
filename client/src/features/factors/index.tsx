import { useQueryClient } from '@tanstack/react-query'
import { Fingerprint, KeyRound, Pencil, ShieldAlert, ShieldCheck, Smartphone, Trash2 } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { Text, View } from 'react-native'
import QRCode from 'react-native-qrcode-svg'
import { changeFactors, registerKey, type FactorAction, type FactorKey, type Factors, type Options,
  type Proof } from '../../api/factors'
import { ApiError } from '../../api/transport'
import { Action } from '../../ui/controls'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { access } from '../accessStrings'
import { Approvals } from '../approvals'
import { useChats } from '../chatContext'
import { localDate, unlockTime } from '../devices/strings'
import { ErrorText, Label, LoadState, Note, Option } from '../groups/controls'
import { Field, useFactors, Verify } from './Verify'
import { factors as s, factorError } from './strings'

type Selection = { action: FactorAction; key?: FactorKey }
type Enrollment = { challenge: Options } | { secret: string; challenge_id: string }

function Edit({ data, selection, cancel, done }: {
  data: Factors; selection: Selection; cancel: () => void; done: () => void
}) {
  const { colors } = useTheme()
  const { session: { profile, session_id: id } } = useChats()
  const { action, key } = selection
  const [name, setName] = useState(key?.name ?? '')
  const [password, setPassword] = useState('')
  const [code, setCode] = useState('')
  const [enrollment, setEnrollment] = useState<Enrollment>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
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
    if (busy || !enrollment) return
    setBusy(true)
    setError('')
    try {
      if ('challenge' in enrollment) await registerKey(id, enrollment.challenge, name.trim(), device)
      else await changeFactors(id, { action: 'totp_finish', proof: { challenge_id: enrollment.challenge_id, totp: code } })
      if (active.current) done()
    } catch (reason) {
      setError(factorError(reason))
      setCode('')
    } finally { setBusy(false) }
  }

  return <View style={{ gap: 14 }}>
    <Label>{replace ? s.replace : s[action]}</Label>
    {key && <Note>{key.name}</Note>}
    {rotating && <Note>{s.rotate}</Note>}
    {device && <Note>{s.trusted}</Note>}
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
      <View style={{ alignSelf: 'center', maxWidth: '100%' }}>
        <QRCode value={'otpauth://totp/SimpleChat%3A' + profile.account_id +
          '?secret=' + encodeURIComponent(enrollment.secret) + '&issuer=SimpleChat&digits=6&period=30'}
          size={188} quietZone={12} />
      </View>
      <Text selectable style={{ color: colors.text, fontSize: 16, textAlign: 'center' }}>{enrollment.secret}</Text>
      <Field label={s.code} type="code" value={code} set={setCode} disabled={busy} onSubmit={finish} />
      <Action label={s.setup} disabled={code.length !== 6} onPress={finish} busy={busy} />
    </> : <>
      <Note>{name.trim()}</Note>
      <Action label={device ? s.trust : s.register} busy={busy} onPress={finish} />
    </>}
    {!!error && <ErrorText text={error} />}
    <Action label={s.cancel} onPress={cancel} disabled={busy} />
  </View>
}

export function SecuritySettings() {
  const { session: { session_id: id }, show } = useChats()
  const { colors } = useTheme()
  const client = useQueryClient()
  const { data, isPending, refetch } = useFactors()
  const [selection, select] = useState<Selection>()
  const [saved, setSaved] = useState(false)
  const until = data?.restricted_until
  useEffect(() => {
    if (!until) return
    const delay = Date.parse(until) - Date.now()
    if (delay <= 0) return
    const handle = setTimeout(() => void refetch(), delay + 100)
    return () => clearTimeout(handle)
  }, [until, refetch])
  if (!data) return <LoadState pending={isPending} retry={refetch} />
  const restricted = !!until
  const loginKeys = data.keys.filter(key => !key.trusted)
  const devices = data.keys.filter(key => key.trusted)
  function edit(action: FactorAction, key?: FactorKey) {
    setSaved(false)
    select({ action, key })
  }
  function done() {
    select(undefined)
    setSaved(true)
    for (const resource of ['factors', 'devices', 'security']) {
      void client.invalidateQueries({ queryKey: [resource, id] })
    }
  }
  if (selection && !restricted) return <Edit data={data} selection={selection} cancel={() => select(undefined)} done={done} />
  const password = data.password_enabled
  function keyRow(key: FactorKey) {
    const last = !key.trusted && !password && loginKeys.length === 1
    return <View key={key.id} style={{ gap: 4, padding: 12, borderRadius: 12, backgroundColor: colors.canvas }}>
      <Label>{key.name}</Label>
      <Note>{s.created(localDate(key.created_at))}</Note>
      <Note>{key.last_used_at ? s.lastUse(localDate(key.last_used_at)) : s.notUsed}</Note>
      <Option icon={Pencil} label={s.key_rename} disabled={restricted} onPress={() => edit('key_rename', key)} />
      {last ? <Note>{s.lastKey}</Note> :
        <Option icon={Trash2} label={s.key_remove} danger disabled={restricted} onPress={() => edit('key_remove', key)} />}
    </View>
  }
  return <View style={{ gap: 12 }}>
    {saved && <Text accessibilityLiveRegion="polite" style={{ color: colors.accent }}>{s.verified}</Text>}
    {restricted && until && <Note>{s.wait(unlockTime(until))}</Note>}
    <Approvals factors={data} restricted={restricted} />
    <Option icon={ShieldAlert} label="Мой аккаунт взломан" danger onPress={() => show('emergency')} />
    <Label>{s.passwordTitle}</Label>
    <Note>{password ? s.passwordOn : s.passwordOff}</Note>
    {password && <Option label={s.password_change} icon={KeyRound} disabled={restricted} onPress={() => edit('password_change')} />}
    {password && !loginKeys.length ? <Note>{s.addKey}</Note> : password && !data.codes_ready ? <Note>{s.needCodes}</Note> :
      <Option label={password ? s.password_disable : s.password_enable} icon={KeyRound} danger={password}
        disabled={restricted} onPress={() => edit(password ? 'password_disable' : 'password_enable')} />}
    <Label>{s.totp}</Label>
    <Note>{data.totp_enabled ? password ? s.totpOn : s.dormant : s.totpOff}</Note>
    {password && <>
      <Option label={data.totp_enabled ? s.replace : s.totp_start} icon={Smartphone} disabled={restricted}
        onPress={() => edit('totp_start')} />
      {data.totp_enabled && <Option label={s.totp_remove} icon={Trash2} danger disabled={restricted}
        onPress={() => edit('totp_remove')} />}
    </>}
    <Label>{s.keys}</Label>
    <Note>{s.loginKey}</Note>
    {loginKeys.map(keyRow)}
    <Option label={s.key_start} icon={Fingerprint} disabled={restricted} onPress={() => edit('key_start')} />
    <Label>{s.devices}</Label>
    <Note>{s.trusted}</Note>
    {devices.map(keyRow)}
    <Option label={s.device_start} icon={KeyRound} disabled={restricted} onPress={() => edit('device_start')} />
    <Label>{ru.recovery}</Label>
    <Note>{data.codes_ready ? s.codes : s.needCodes}</Note>
    <Option label={ru.recovery} icon={ShieldCheck} onPress={() => show('recovery')} />
  </View>
}
