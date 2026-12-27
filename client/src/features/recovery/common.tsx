import { Eye, EyeOff } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { AppState, View, type TextInputProps } from 'react-native'
import { ApiError } from '../../api/transport'
import { isIOS } from '../../platform/apple'
import { CheckRow } from '../../ui/CheckRow'
import { AppText, Field, Notice } from '../../ui/controls'
import { radius, space } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import { Label, Note, Option } from '../groups/controls'
import { deviceOptions, confirmDevice } from '../../api/recovery'
import { getKey } from '../../platform/passkeys'
import type { Pending } from './protocol'

export const methods = {
  code: 'Резервный код', device: 'Доверенное устройство', contacts: 'Доверенные контакты',
}
export const purposes = { full: 'Восстановить доступ', totp: 'Заменить утраченный TOTP' }
export const when = (value: string) => new Date(value).toLocaleString('ru-RU')

export async function approveDevice(id: string) {
  const { challenge_id, options } = await deviceOptions(id)
  await confirmDevice(id, challenge_id, await getKey(options, true))
}

function describe(reason: unknown) {
  if (reason instanceof ApiError) {
    switch (reason.code) {
      case 'invalid_recovery': return 'Не удалось подтвердить заявку. Проверьте код, срок и одобрения.'
      case 'invalid_totp': return 'Проверьте код из приложения и попробуйте ещё раз.'
      case 'invalid_password': return 'Введите от 12 до 128 символов. Прежний пароль использовать нельзя.'
      case 'session_restricted': return 'Для этого действия нужно подтвердить устройство.'
      case 'network_error': return 'Нет связи с сервером. Повторите попытку.'
    }
    if (reason.status === 429) return 'Слишком много попыток. Попробуйте позже.'
    if (reason.status === 404) return 'Данные недоступны. Проверьте имя или обновите список.'
  }
  if (reason instanceof Error && reason.message === 'missing_recovery_key') {
    return 'Ключ заявки не найден. Вернитесь на устройство, где начали восстановление.'
  }
  return 'Не удалось выполнить действие. Повторите попытку на этом устройстве.'
}

export function useTask(initiallyBusy = false) {
  const lock = useRef(false)
  const [busy, setBusy] = useState(initiallyBusy)
  const [error, setError] = useState('')
  async function run(task: () => Promise<void>) {
    if (lock.current) return
    lock.current = true
    setBusy(true)
    setError('')
    try { await task() }
    catch (reason) { setError(describe(reason)) }
    finally { lock.current = false; setBusy(false) }
  }
  return { busy, run, clear: () => setError(''), feedback: error ? <Notice text={error} /> : null }
}

export function Input({ label, ...props }: TextInputProps & { label: string; confirmation?: boolean }) {
  return <Field label={label} autoCorrect={false} autoCapitalize="none" autoComplete="off" {...props} />
}

export function Phrase({ request }: { request: Pending }) {
  const { colors } = useTheme()
  return <View style={{ padding: space.lg, gap: space.sm, backgroundColor: colors.canvas, borderRadius: radius.field }}>
    <Note>Контрольная фраза</Note>
    <AppText selectable variant="headline">{request.phrase}</AppText>
    <Note>Заявка действует до {when(request.expires_at)}</Note>
  </View>
}

export function CodesList({ codes, saved, onChange, busy }: {
  codes: string[]; saved: boolean; onChange: (saved: boolean) => void; busy: boolean
}) {
  const { colors } = useTheme()
  const [visibility, setVisibility] = useState<'initial' | 'shown' | 'hidden'>(isIOS ? 'initial' : 'shown')
  const shown = visibility === 'shown'
  useEffect(() => {
    if (!isIOS || !shown) return
    const sub = AppState.addEventListener('change', state => { if (state !== 'active') setVisibility('hidden') })
    return () => sub.remove()
  }, [shown])
  return <View style={{ gap: space.md }}>
    <Label>Новые резервные коды</Label>
    <Note>Сохраните их в надёжном месте. Каждый код действует один раз. После закрытия окна список исчезнет.</Note>
    {isIOS && <Option label={shown ? 'Скрыть коды' : 'Показать коды'} icon={shown ? EyeOff : Eye}
      symbol={shown ? 'eye.slash' : 'eye'} onPress={() => setVisibility(shown ? 'hidden' : 'shown')} />}
    {shown && <View {...(!isIOS && { role: 'group' as const, accessibilityLabel: 'Резервные коды' })}
      style={{ backgroundColor: colors.surface, padding: space.md, borderRadius: radius.field }}>
      {isIOS ? codes.map((code, index) => <View key={index} accessible accessibilityRole="text"
        accessibilityLabel={`Код ${index + 1} из ${codes.length}, ${code}`}>
        <AppText selectable accessible={false} accessibilityElementsHidden
          style={{ fontFamily: 'Menlo', fontSize: 14, lineHeight: 23 }}>{code}</AppText>
      </View>) :
        <AppText selectable style={{ fontFamily: 'monospace', fontSize: 14, lineHeight: 23 }}>{codes.join('\n')}</AppText>}
    </View>}
    {visibility !== 'initial' && <CheckRow label="Я сохранил коды" checked={saved} onChange={onChange} busy={busy} />}
  </View>
}
