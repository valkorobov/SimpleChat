import { Check } from 'lucide-react-native'
import { useRef, useState } from 'react'
import { Platform, Pressable, View, type TextInputProps } from 'react-native'
import { ApiError } from '../../api/transport'
import { AppText, Field, Notice } from '../../ui/controls'
import { layout, radius, space } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { useTheme } from '../../ui/theme'
import { Label, Note } from '../groups/controls'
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
  return <View style={{ gap: space.sm }}>
    <AppText variant="callout" style={{ fontWeight: '500' }}>{label}</AppText>
    <Field autoCorrect={false} autoCapitalize="none" autoComplete="off" accessibilityLabel={label} {...props} />
  </View>
}

export function Phrase({ request }: { request: Pending }) {
  const { colors } = useTheme()
  return <View style={{ padding: space.lg, gap: space.sm, backgroundColor: colors.canvas, borderRadius: radius.field }}>
    <Note>Контрольная фраза</Note>
    <AppText selectable variant="headline">{request.phrase}</AppText>
    <Note>Заявка действует до {when(request.expires_at)}</Note>
  </View>
}

export function CodesList({ codes, saved, onChange }: { codes: string[]; saved: boolean; onChange: (saved: boolean) => void }) {
  const { colors } = useTheme()
  return <View style={{ gap: space.md }}>
    <Label>Новые резервные коды</Label>
    <Note>Сохраните их в надёжном месте. Каждый код действует один раз. После закрытия окна список исчезнет.</Note>
    <AppText selectable accessibilityLabel="Резервные коды" style={{
      fontFamily: Platform.OS === 'ios' ? 'Menlo' : 'monospace', fontSize: 14, lineHeight: 23,
      backgroundColor: colors.surface, padding: space.md, borderRadius: radius.field,
    }}>{codes.join('\n')}</AppText>
    <Pressable accessibilityRole="checkbox" accessibilityLabel="Я сохранил коды" aria-checked={saved}
      onPress={() => onChange(!saved)} style={({ pressed }) => [layout.row,
        { borderRadius: radius.field, backgroundColor: pressed ? colors.pressed : 'transparent' }]}>
      <View style={{ width: 24, height: 24, alignItems: 'center', justifyContent: 'center',
        borderColor: saved ? colors.accent : colors.outline, borderWidth: 1, borderRadius: 6,
        backgroundColor: saved ? colors.accent : colors.surface }}>
        {saved && <SymbolIcon icon={Check} symbol="checkmark" size={16} color={colors.onAccent} bold />}
      </View>
      <AppText style={{ flex: 1 }}>Я сохранил коды</AppText>
    </Pressable>
  </View>
}
