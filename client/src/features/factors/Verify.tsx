import { useQuery } from '@tanstack/react-query'
import { Fingerprint } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { Text, TextInput, View } from 'react-native'
import { listFactors, verifyKey, type Proof } from '../../api/factors'
import { Action } from '../../ui/controls'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { ErrorText, Label, LoadState } from '../groups/controls'
import { factors as s, factorError } from './strings'
import { factorRecheck } from './recheck'

export function Field({ label, value, set, type = 'name', disabled, onSubmit }: {
  label: string; value: string; set: (value: string) => void; disabled?: boolean
  type?: 'name' | 'password' | 'new-password' | 'code'; onSubmit?: () => void
}) {
  const { colors } = useTheme()
  const code = type === 'code'
  return <View style={{ gap: 6 }}>
    <Text style={{ color: colors.text, fontSize: 15, fontWeight: '500' }}>{label}</Text>
    <TextInput value={value} onChangeText={value => set(code ? value.replace(/\D/g, '').slice(0, 6) : value)}
      editable={!disabled} accessibilityLabel={label} autoCorrect={false} autoCapitalize="none" spellCheck={false}
      secureTextEntry={type === 'password' || type === 'new-password'} onSubmitEditing={onSubmit}
      autoComplete={code ? 'one-time-code' : type === 'name' ? 'off' : type === 'password' ? 'current-password' : type}
      keyboardType={code ? 'number-pad' : 'default'} maxLength={type === 'name' ? 80 : undefined}
      style={{ minHeight: 46, paddingHorizontal: 12, fontSize: 16, color: colors.text, borderRadius: 12,
        borderColor: colors.outline, borderWidth: 1 }} />
  </View>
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
  useEffect(() => {
    active.current = true
    return () => { active.current = false }
  }, [])
  if (!data) return <LoadState pending={isPending} retry={refetch} />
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
  return <View style={{ gap: 12 }}>
    <Label>{s.confirm}</Label>
    {withKey && <Action label={s.keyConfirm} icon={Fingerprint} disabled={disabled || !!busy}
      busy={busy === 'key'} onPress={() => submit('key')} />}
    {withPassword && <>
      <Field label={s.password} type="password" value={password} set={setPassword} disabled={!!busy}
        onSubmit={() => submit('password')} />
      {needCode && <Field label={s.code} type="code" value={totp} set={setTotp} disabled={!!busy}
        onSubmit={() => submit('password')} />}
      <Action label={s.passwordConfirm} disabled={!canSubmit || !!busy} busy={busy === 'password'}
        onPress={() => submit('password')} />
    </>}
    {!withPassword && !withKey && <ErrorText text={s.lastKey} />}
    {!!error && <ErrorText text={error} />}
  </View>
}
