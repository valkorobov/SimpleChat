import { useQuery, useQueryClient } from '@tanstack/react-query'
import { randomUUID } from 'expo-crypto'
import { Check, KeyRound, ShieldAlert, Smartphone } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { Pressable, Text, View } from 'react-native'
import { getReview, updateReview, type Review } from '../../api/approvals'
import { changeFactors } from '../../api/factors'
import { listDevices } from '../../api/security'
import { ApiError } from '../../api/transport'
import { isIPhone } from '../../platform/iphone'
import { Action, AppText, ListRow } from '../../ui/controls'
import { layout, radius, space } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { unlockTime } from '../devices/strings'
import { Verify, useFactors } from '../factors/Verify'
import { ErrorText, Label, LoadState, Note, Option, Section } from '../groups/controls'

const checks = [
  ['factors', 'Проверить ключи доступа и доверенные устройства'],
  ['factors', 'Проверить пароль и приложение-аутентификатор'],
  ['recovery', 'Проверить доверенные контакты'],
  ['recovery', 'Заменить и сохранить резервные коды'],
] as const

export function Emergency({ confirmDevice }: { confirmDevice?: () => void }) {
  const { colors } = useTheme()
  const { session, show } = useChats()
  const id = session.session_id
  const client = useQueryClient()
  const factors = useFactors()
  const devices = useQuery({
    queryKey: ['devices', id], queryFn: ({ signal }) => listDevices(id, signal), gcTime: 0, retry: false,
  })
  const queryKey = ['approvals', id, 'review']
  const review = useQuery({
    queryKey, queryFn: ({ signal }) => getReview(id, signal), gcTime: 0, retry: false, networkMode: 'always',
  })
  // Retry a lost response with the same operation ID. On reopening, always
  // consult the server before offering to revoke sessions again.
  const [operation, setOperation] = useState(() => randomUUID())
  const [restart, setRestart] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const current = devices.data?.items.find(device => device.is_current)
  const state = review.data
  const data = factors.data
  if (state === undefined || review.isError || !data || !current) return <LoadState pending={review.isPending || factors.isPending || devices.isPending}
    retry={() => { void review.refetch(); void devices.refetch(); void factors.refetch() }} />
  if (data.restricted_until) return <View style={{ gap: 12 }}>
    <Label>Сначала подтвердите устройство</Label>
    <Note>Ограничения действуют до {unlockTime(data.restricted_until)}. Подтвердите устройство доверенным ключом или запустите защиту из другой сессии без ограничений.</Note>
    <Note>Если устройства недоступны, воспользуйтесь восстановлением на экране входа.</Note>
    <Option icon={KeyRound} symbol="checkmark.shield" label="Подтверждение устройства"
      onPress={confirmDevice ?? (() => show('factors'))} />
  </View>
  async function save(next: Review, finish = false) {
    if (saving) return
    setSaving(true)
    setError('')
    try {
      await updateReview(id, { ...next, finish })
      if (finish && mounted.current) show('factors')
    } catch (reason) {
      setError(reason instanceof ApiError && reason.code === 'review_closed'
        ? 'Проверка уже завершена или запущена заново.' : ru.network)
    } finally {
      if (finish) void client.invalidateQueries({ queryKey: ['security', id] })
      await client.invalidateQueries({ queryKey })
      setSaving(false)
    }
  }
  if (state && (!restart || state.id === operation)) return <View style={{ gap: 12 }}>
    <Label>Проверка безопасности</Label>
    <Note>Другие сессии завершены. Незавершённые заявки на вход и восстановление отменены.</Note>
    <Note>Способы входа остаются действующими. Отзовите незнакомые ключи и контакты, замените скомпрометированные данные.</Note>
    {!!error && <ErrorText text={error} />}
    <Label>Осталось шагов · {checks.length - state.done.length}</Label>
    {checks.map(([target, label], index) => {
      const checked = state.done.includes(index)
      return <View key={label} style={{ backgroundColor: colors.surface, borderColor: colors.divider,
        borderWidth: isIPhone ? 0 : 1, borderRadius: radius.panel, padding: space.sm }}>
        <ListRow label={label} disclosure disabled={saving} onPress={() => show(target)} />
        <Pressable accessibilityRole="checkbox" accessibilityLabel={'Проверено · ' + label} disabled={saving}
          accessibilityState={{ checked, disabled: saving }} onPress={() => void save({ ...state, done: checked ?
            state.done.filter(item => item !== index) : [...state.done, index] })}
          style={{ flexDirection: 'row', gap: 10, paddingHorizontal: 8, minHeight: 44, alignItems: 'center' }}>
          <View style={{ borderRadius: 5, borderColor: colors.outline, borderWidth: 1, width: 23, height: 23 }}>
            {checked && <SymbolIcon icon={Check} symbol="checkmark" size={20} color={colors.accent} />}
          </View>
          <Text style={{ color: colors.text, fontSize: 15 }}>Проверено</Text>
        </Pressable>
      </View>
    })}
    <Action label="Закончить проверку" disabled={saving || state.done.length !== checks.length} onPress={() => save(state, true)} />
    <Option label="Запустить защиту ещё раз" icon={ShieldAlert} symbol="exclamationmark.shield" danger disabled={saving}
      confirmation="Начать новую проверку и запросить повторное подтверждение личности?"
      onPress={() => { setOperation(randomUUID()); setRestart(true); setError('') }} />
  </View>
  return <View style={{ gap: space.lg }}>
    <Section>
      <View style={[layout.row, isIPhone && { padding: space.md }]}>
        {isIPhone && <SymbolIcon icon={Smartphone} symbol="iphone" size={28} color={colors.accent} />}
        <View style={{ flex: 1, gap: space.xs }}>
          <Label>Вы останетесь в аккаунте здесь</Label>
          <Note>{current.device_name} · {current.os}</Note>
        </View>
      </View>
    </Section>
    <AppText>Другие устройства выйдут из аккаунта. Заявки на вход и восстановление будут отменены.</AppText>
    <Note>Ключи и пароли сохранятся. После подтверждения проверьте каждый способ входа и восстановления.</Note>
    {!!error && <ErrorText text={error} />}
    <Verify action="emergency" target={operation} onConfirm={async proof => {
      try {
        await changeFactors(id, { action: 'emergency', proof, target: operation })
        setRestart(false)
        setError('')
      } finally {
        for (const resource of ['devices', 'approvals', 'security', 'factors']) {
          void client.invalidateQueries({ queryKey: [resource, id] })
        }
      }
    }} />
  </View>
}
