import { useState, type ReactNode } from 'react'
import type { Setup } from '../../api/recovery'
import { createKey, getKey, getPasskeyNotice } from '../../platform/passkeys'
import { Action } from '../../ui/controls'
import { Enrollment } from '../factors/Enrollment'
import { Field } from '../factors/Verify'
import { errors, factors } from '../factors/strings'
import { ErrorText, Label, Note } from '../groups/controls'
import { CodesList, when } from './common'
import type { Purpose } from './protocol'

export function SetupForm({ setup, purpose, busy, feedback, onFinish }: {
  setup: Setup; purpose: Purpose; busy: boolean; feedback: ReactNode
  onFinish: (prepare: () => Promise<object>) => void
}) {
  const [saved, setSaved] = useState(false)
  const [password, setPassword] = useState('')
  const [repeat, setRepeat] = useState('')
  const [totp, setTotp] = useState('')
  const length = [...password].length
  const valid = !setup.password_required || (length >= 12 && length <= 128 && password === repeat)
  const passkeyNotice = getPasskeyNotice()
  const unavailable = setup.passkey_required && !!passkeyNotice
  const canFinish = saved && valid && !unavailable && (!setup.totp_secret || totp.length === 6)
  function finish() { if (canFinish && !busy) onFinish(prepare) }

  async function prepare() {
    let credential
    if (setup.passkey_required) {
      if (!setup.passkey_options || !setup.passkey_challenge_id) throw new Error('incomplete_challenge')
      const verify = purpose === 'totp' ? getKey : createKey
      credential = await verify(setup.passkey_options)
    }
    return {
      session: setup.session, saved, password: setup.password_required ? password : undefined,
      totp: setup.totp_secret ? totp : undefined,
      challenge_id: setup.passkey_challenge_id ?? undefined, credential,
    }
  }
  return <>
    <Note>Завершите настройку до {when(setup.expires_at)}. Если закроете окно, придётся начать заново.</Note>
    {setup.password_required && <>
      <Field label="Новый пароль" type="new-password" value={password} set={setPassword} disabled={busy} />
      <Note>Используйте от 12 до 128 символов. Прежний пароль не подойдёт.</Note>
      <Field label="Повторите пароль" type="new-password" value={repeat} set={setRepeat} disabled={busy} />
      {!!repeat && repeat !== password && <ErrorText text="Пароли не совпадают" />}
    </>}
    {setup.passkey_required && <Note>{purpose === 'totp'
      ? 'При завершении подтвердите действующий ключ доступа.'
      : 'При завершении создайте новый ключ доступа. Вход по паролю останется выключенным.'}</Note>}
    <CodesList codes={setup.codes} saved={saved} onChange={setSaved} busy={busy} />
    {setup.totp_secret && <>
      <Label>Новая запись SimpleChat</Label>
      <Note>{factors.enroll}</Note>
      <Enrollment secret={setup.totp_secret}
        uri={'otpauth://totp/SimpleChat?issuer=SimpleChat&secret=' + encodeURIComponent(setup.totp_secret)} />
      <Field type="code" label={factors.code} value={totp} set={setTotp} disabled={busy} onSubmit={finish} />
    </>}
    {feedback}
    {unavailable && passkeyNotice && <Note>{errors[passkeyNotice]}</Note>}
    <Action confirmation label="Завершить восстановление" busy={busy} onPress={finish} disabled={!canFinish} />
  </>
}
