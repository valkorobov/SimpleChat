import { useQuery } from '@tanstack/react-query'
import { Fingerprint } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { View } from 'react-native'
import { listFactors, verifyKey, type Proof } from '../../api/factors'
import { getPasskeyNotice } from '../../platform/passkeys'
import { useStepFocus } from '../../ui/dialogStep'
import { Action, Field as FormField, Notice } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { useChats } from '../chatContext'
import { Label, LoadState, Note } from '../groups/controls'
import { errors, factors as s, factorError } from './strings'
import { factorRecheck } from './recheck'

export function Field({ label, value, set, type = 'name', disabled, onSubmit }: {
  label: string; value: string; set: (value: string) => void; disabled?: boolean
  type?: 'name' | 'password' | 'new-password' | 'code'; onSubmit?: () => void
}) {
  const code = type === 'code'
  return <FormField label={label} value={value} confirmation={!!onSubmit}
    onChangeText={value => set(code ? value.replace(/\D/g, '').slice(0, 6) : value)}
    editable={!disabled} autoCorrect={false} autoCapitalize="none" spellCheck={false}
    secureTextEntry={type === 'password' || type === 'new-password'} onSubmitEditing={onSubmit}
    autoComplete={code ? 'one-time-code' : type === 'name' ? 'off' : type === 'password' ? 'current-password' : type}
    keyboardType={code ? 'number-pad' : 'default'} maxLength={type === 'name' ? 80 : undefined} />
}

export function useFactors() {
  const { session: { session_id: id } } = useChats()
  return useQuery({
    queryKey: ['factors', id], queryFn: ({ signal }) => listFactors(id, signal),
    refetchInterval: query => factorRecheck(query.state.data?.restricted_until),
    gcTime: 0, staleTime: 10_000, retry: false, networkMode: 'always',
  })
}

export function Verify({ action, target, onConfirm, disabled }: {
  action: string; target?: string; onConfirm: (proof: Proof) => Promise<void>; disabled?: boolean
}) {
  const { session } = useChats()
  const { data, isPending, refetch } = useFactors()
  const [password, setPassword] = useState('')
  const [totp, setTotp] = useState('')
  const [busy, setBusy] = useState<'key' | 'password'>()
  const [error, setError] = useState('')
  const active = useRef(true)
  const submitting = useRef(false)
  const form = useStepFocus(!!data && !busy && (action === 'revoke' || !!error))
  useEffect(() => {
    active.current = true
    return () => { active.current = false }
  }, [])
  if (!data) return <LoadState loading="Загружаем способы входа" pending={isPending} retry={refetch} />
  const passkeyNotice = getPasskeyNotice()
  const withPassword = data.password_enabled && action !== 'password_enable' && action !== 'password_disable'
  const withKey = data.keys.some(key => !key.trusted && (action !== 'key_remove' || key.id !== target))
  const needCode = withPassword && data.totp_enabled
  const canSubmit = !disabled && !!password && (!needCode || totp.length === 6)
  async function submit(method: 'key' | 'password') {
    if (submitting.current || disabled || (method === 'password' && !canSubmit)) return
    submitting.current = true
    setBusy(method)
    setError('')
    try {
      const proof = method === 'key' ? await verifyKey(session.session_id, action, target) :
        { password, totp: needCode ? totp : undefined }
      if (active.current) await onConfirm(proof)
    } catch (reason) {
      if (active.current) setError(factorError(reason))
    } finally {
      submitting.current = false
      if (active.current) { setTotp(''); setPassword(''); setBusy(undefined) }
    }
  }
  return <View ref={form} style={{ gap: space.md }}>
    <Label>{s.confirm}</Label>
    {withKey && passkeyNotice && <Note>{errors[passkeyNotice]}</Note>}
    {withKey && <Action label={s.keyConfirm} icon={Fingerprint} symbol="person.badge.key" disabled={disabled || !!busy || !!passkeyNotice}
      busy={busy === 'key'} onPress={() => submit('key')} />}
    {withPassword && <>
      <Field label={s.password} type="password" value={password} set={setPassword} disabled={!!busy}
        onSubmit={needCode ? undefined : () => submit('password')} />
      {needCode && <Field label={s.code} type="code" value={totp} set={setTotp} disabled={!!busy}
        onSubmit={() => submit('password')} />}
      <Action confirmation label={s.passwordConfirm} disabled={!canSubmit || !!busy} busy={busy === 'password'}
        onPress={() => submit('password')} />
    </>}
    {!withPassword && !withKey && <Notice text={s.lastKey} />}
    {!!error && <Notice text={error} />}
  </View>
}
