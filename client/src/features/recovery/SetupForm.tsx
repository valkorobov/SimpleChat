import { useState, type ReactNode } from 'react'
import { Text, View } from 'react-native'
import QRCode from 'react-native-qrcode-svg'
import type { Setup } from '../../api/recovery'
import { createKey, getKey } from '../../platform/passkeys'
import { Action } from '../../ui/controls'
import { useTheme } from '../../ui/theme'
import { Field } from '../factors/Verify'
import { factors } from '../factors/strings'
import { ErrorText, Label, Note } from '../groups/controls'
import { CodesList, when } from './common'
import type { Purpose } from './protocol'

export function SetupForm({ setup, purpose, busy, feedback, onFinish }: {
  setup: Setup; purpose: Purpose; busy: boolean; feedback: ReactNode
  onFinish: (prepare: () => Promise<object>) => void
}) {
  const { colors } = useTheme()
  const [saved, setSaved] = useState(false)
  const [password, setPassword] = useState('')
  const [repeat, setRepeat] = useState('')
  const [totp, setTotp] = useState('')
  const length = [...password].length
  const valid = !setup.password_required || (length >= 12 && length <= 128 && password === repeat)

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
    <CodesList codes={setup.codes} saved={saved} onChange={setSaved} />
    {setup.totp_secret && <>
      <Label>Новая запись SimpleChat</Label>
      <Note>{factors.enroll}</Note>
      <View style={{ alignSelf: 'center' }}>
        <QRCode value={'otpauth://totp/SimpleChat?issuer=SimpleChat&secret=' + encodeURIComponent(setup.totp_secret)}
          size={180} quietZone={8} />
      </View>
      <Text selectable style={{ color: colors.text }}>{setup.totp_secret}</Text>
      <Field type="code" label={factors.code} value={totp} set={setTotp} disabled={busy} />
    </>}
    {feedback}
    <Action label="Завершить восстановление" busy={busy} onPress={() => onFinish(prepare)}
      disabled={!saved || !valid || (!!setup.totp_secret && totp.length !== 6)} />
  </>
}
