import { Clock, HardDrive, Trash2 } from 'lucide-react-native'
import { useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Alert, View } from 'react-native'
import { mediaCache } from '../../storage/media'
import { lifetimes, limits, MiB, type MediaPreferences, type Usage } from '../../storage/mediaIndex'
import { AppText, ListRow, Notice, Spinner, StatusText } from '../../ui/controls'
import { layout, space, target } from '../../ui/metrics'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { bytes } from '../media/strings'
import { Live } from '../offline/Live'
import { MediaOwner } from '../offline/MediaOwner'
import { SettingsGroup } from './Group'

const categories = [
  ['history', 'Чаты и сообщения'], ['photo', 'Фотографии'], ['preview', 'Превью'],
  ['avatar', 'Аватары'], ['sticker', 'Стикеры'],
] as const
const size = (n: number) => n >= 1024 * MiB
  ? (n / (1024 * MiB)).toLocaleString('ru-RU', { maximumFractionDigits: 2 }) + ' ГиБ' : bytes(n)
const daysLabel = (days: number) => days ? days + ' дней' : 'Без ограничения'

export function DataStorage({ onCleared }: { onCleared?: () => void }) {
  const { colors } = useTheme()
  const live = useContext(Live)
  const access = useContext(MediaOwner)
  const owner = onCleared ? (access?.readOnly ? access.owner : undefined) : live?.owner
  const current = useRef(owner)
  useLayoutEffect(() => {
    current.current = owner
    return () => { current.current = undefined }
  }, [owner])
  const [usage, setUsage] = useState<Usage>()
  const [busy, setBusy] = useState(true)
  const [cleared, setCleared] = useState(false)
  const [failed, setFailed] = useState(false)
  const [select, setSelect] = useState<'limit' | 'days'>()
  const update = useCallback(async (action?: 'clear' | MediaPreferences) => {
    if (!owner) return
    setBusy(true)
    setSelect(undefined)
    setCleared(false)
    setFailed(false)
    const result = action === 'clear' ? await mediaCache.clear(owner)
      : action ? await mediaCache.configure(owner, action) : await mediaCache.usage(owner)
    if (result) {
      setUsage(result)
      setCleared(action === 'clear')
    } else setFailed(true)
    setBusy(false)
  }, [owner])
  useEffect(() => { void update() }, [update])

  if (!owner) return null
  const failure = failed && <Notice text="Не удалось обновить данные. Проверьте свободное место и повторите попытку." />
  if (!usage) return busy ? <Spinner color={colors.secondary} /> : <View>
    {failure}<ListRow action label={ru.tryAgain} onPress={() => update()} />
  </View>

  function clear() {
    Alert.alert('Очистить кэш?', 'Приложение удалит с устройства копии чатов и медиа. Для повторной загрузки потребуется интернет. Черновики и позиция чтения сохранятся.', [
      { text: 'Отмена', style: 'cancel' },
      { text: 'Очистить', style: 'destructive', onPress: () => {
        // An alert can outlive the local reader. A completed clear can also
        // report failure after committing the removal of the list and index.
        if (owner && current.current === owner) void update('clear').finally(onCleared)
      } },
    ])
  }
  const used = usage.avatar + usage.sticker + usage.photo + usage.preview
  return <View style={{ gap: space.xl }} testID="storage-settings">
    <SettingsGroup title={'Кэш на устройстве · ' + size(usage.history + used)}>
      {categories.map(([id, label]) => <View key={id} accessible accessibilityLabel={label + ', ' + size(usage[id])}
        style={[layout.row, { minHeight: target, paddingHorizontal: space.lg, paddingVertical: space.sm }]}>
        <AppText style={{ flex: 1 }}>{label}</AppText>
        <AppText tone="secondary" style={{ fontVariant: ['tabular-nums'] }}>{size(usage[id])}</AppText>
      </View>)}
    </SettingsGroup>
    <SettingsGroup title={'Медиа · ' + size(used) + ' из ' + size(usage.limit)}
      note="Срок отсчитывается с последнего просмотра. Когда кэш достигает лимита, первыми удаляются файлы, которые давно не открывали. Без сети переписка доступна до 24 часов после проверки доступа.">
      <ListRow label="Лимит медиа" icon={HardDrive} symbol="internaldrive" value={size(usage.limit)}
        disabled={busy} disclosure onPress={() => setSelect(select === 'limit' ? undefined : 'limit')} />
      {select === 'limit' && limits.map(n => <ListRow key={n} label={size(n)} checked={usage.limit === n}
        disabled={busy} onPress={() => update({ limit: n, days: usage.days })} />)}
      <ListRow label="Срок хранения" icon={Clock} symbol="clock" value={daysLabel(usage.days)}
        disabled={busy} disclosure onPress={() => setSelect(select === 'days' ? undefined : 'days')} />
      {select === 'days' && lifetimes.map(n => <ListRow key={n} label={daysLabel(n)} checked={usage.days === n}
        disabled={busy} onPress={() => update({ limit: usage.limit, days: n })} />)}
    </SettingsGroup>
    <SettingsGroup note="Черновики и позиция чтения сохранятся. Для повторной загрузки чатов и медиа потребуется сеть.">
      <ListRow label="Очистить кэш" icon={Trash2} symbol="trash" busy={busy} danger onPress={clear} />
    </SettingsGroup>
    {cleared && <StatusText testID="cache-cleared" tone="secondary" variant="callout">Кэш очищен</StatusText>}
    {failure}
  </View>
}
