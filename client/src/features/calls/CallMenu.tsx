import { Activity, ChevronLeft, Gauge, MonitorUp, Signal, SunDim, X } from 'lucide-react-native'
import { useEffect, useState } from 'react'
import { ScrollView, StyleSheet, View } from 'react-native'
import { useSafeAreaInsets } from 'react-native-safe-area-context'
import { Action, AppText, IconButton, ListRow, Separator } from '../../ui/controls'
import { layout, radius, space } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import type { Calls, CallStats, CallStatus, Quality, Savings, StreamStats } from './model'
import { Layer } from './VideoStage'
import { features } from './features'

const quality = {
  auto: 'Авто (до 4K)', '1440p': 'До 1440p', '1080p': 'До 1080p',
  '720p': 'До 720p', '480p': 'До 480p', '360p': 'До 360p',
}
const savings = { off: 'Выкл.', mobile: 'На мобильной сети', always: 'Всегда' }
const routes = { direct: 'Напрямую', relay: 'Через TURN', unknown: 'Определяем…' }
const pages = { main: 'Параметры звонка', stats: 'Соединение', quality: 'Качество видео',
  savings: 'Экономия трафика', share: 'Показать экран' }
type Page = keyof typeof pages

function amount(value: number | undefined, unit: string) {
  return value == null ? '—' : value.toLocaleString('ru-RU', { maximumFractionDigits: 1 }) + ' ' + unit
}

function Direction({ title, bytes, audio, video }: {
  title: string; bytes?: number; audio?: StreamStats; video?: StreamStats
}) {
  return <View style={{ gap: space.xs }}>
    <View style={styles.row}>
      <AppText variant="headline">{title}</AppText>
      <AppText variant="callout">{bytes == null ? '—' :
        bytes < 1e6 ? amount(bytes / 1000, 'КБ') : amount(bytes / 1e6, 'МБ')}</AppText>
    </View>
    {([['Звук', audio], ['Видео', video]] as const).map(([label, track]) => <View key={label}>
      <View style={styles.row}>
        <AppText variant="callout">{label} · {track?.codec || '—'}</AppText>
        <AppText variant="callout">{amount(track?.kbps, 'кбит/с')}</AppText>
      </View>
      <View style={styles.row}>
        <AppText variant="caption" tone="secondary">Потери {amount(track?.loss, '%')}</AppText>
        {track?.width && track.height ? <AppText variant="caption" tone="secondary">
          {track.width} × {track.height} · {amount(track.fps, 'кадр/с')}
        </AppText> : null}
      </View>
    </View>)}
  </View>
}

function Statistics({ stats }: { stats?: CallStats }) {
  return <View testID="call-statistics" style={styles.section}>
    <View style={styles.row}>
      <AppText variant="headline" tone="accent">{routes[stats?.route ?? 'unknown']}</AppText>
      <AppText variant="callout">RTT {amount(stats?.rtt, 'мс')}</AppText>
    </View>
    <Separator />
    <Direction title="Отправлено" bytes={stats?.sent} audio={stats?.audioOut} video={stats?.videoOut} />
    <Separator />
    <Direction title="Получено" bytes={stats?.received} audio={stats?.audioIn} video={stats?.videoIn} />
    <AppText variant="caption" tone="secondary">
      Примерный расход за звонок без служебного трафика сети и TURN. RTT — время пути пакета туда и обратно.
    </AppText>
  </View>
}

function Choices<T extends string>({ choices, selected, choose }: {
  choices: Partial<Record<T, string>>; selected: T; choose: (value: T) => void
}) {
  return <>{(Object.keys(choices) as T[]).map(key => choices[key] &&
    <ListRow key={key} label={choices[key]} value={key === selected ? 'Выбрано' : undefined}
      action={key === selected} onPress={() => choose(key)} />)}</>
}

function Traffic({ actions, call }: { actions: Calls; call?: CallStatus }) {
  const [mode, setMode] = useState(actions.getSavings)
  const value = call?.savings ?? mode
  const automatic = actions.mobileAvailable()
  return <>
    <Choices<Savings> choices={{ ...savings, mobile: automatic || value === 'mobile' ? savings.mobile : undefined }}
      selected={value} choose={next => { setMode(next); actions.savings(next) }} />
    <AppText variant="caption" tone="secondary" style={styles.note}>
      {call?.saving && !call.mediaV2 ? 'Экономия только при отправке. ' : ''}
      В экономном режиме камера ограничена до 360p, показ экрана — до 6 кадров/с. Настройка сохраняется на устройстве.
      {!automatic && ' Браузер не сообщает тип сети.'}
    </AppText>
  </>
}

function Blur({ actions, call }: { actions: Calls; call?: CallStatus }) {
  const [active, setActive] = useState(actions.getBlur)
  const value = call?.blurred ?? active
  if ((!features.blur || !(call?.canBlur ?? actions.getCanBlur())) && !value) return null
  return <ListRow icon={SunDim} symbol="person.crop.circle" label={value ? 'Отключить размытие' : 'Размыть фон'}
    subtitle="Для этого и следующих звонков. Некоторые детали фона могут остаться видны."
    onPress={() => { actions.blur(!value); setActive(!value) }} />
}

export function VideoPreferences({ actions }: { actions: Calls }) {
  const [expanded, setExpanded] = useState(false)
  return <>
    <Blur actions={actions} />
    <ListRow icon={Signal} symbol="antenna.radiowaves.left.and.right" label={pages.savings}
      disclosure onPress={() => setExpanded(!expanded)} />
    {expanded && <Traffic actions={actions} />}
  </>
}

export function CallMenu({ call, actions, close }: { call: CallStatus; actions: Calls; close: () => void }) {
  const [page, show] = useState<Page>('main')
  const { colors } = useTheme()
  const insets = useSafeAreaInsets()
  useEffect(() => {
    if (page !== 'stats') return
    actions.diagnostics(true)
    return () => actions.diagnostics(false)
  }, [actions, page])
  return <Layer title={pages[page]} cancel={close}>
    <View style={[styles.backdrop, { paddingTop: insets.top + space.md, paddingBottom: insets.bottom + space.md }]}>
      <View style={[styles.menu, { backgroundColor: colors.surface, borderColor: colors.outline }]}>
        <View style={[layout.row, { paddingHorizontal: space.sm }]}>
          {page !== 'main' && <IconButton icon={ChevronLeft} symbol="chevron.left" label="Назад" onPress={() => show('main')} />}
          <AppText variant="headline" accessibilityRole="header" style={{ flex: 1, paddingLeft: space.sm }}>{pages[page]}</AppText>
          <IconButton icon={X} symbol="xmark" label="Закрыть" onPress={close} />
        </View>
        <Separator />
        <ScrollView key={page} style={{ flexGrow: 0 }} keyboardShouldPersistTaps="handled">
          {page === 'main' && <>
            <ListRow icon={Activity} symbol="waveform.path.ecg" label={pages.stats} disclosure onPress={() => show('stats')} />
            {call.videoEnabled && <>
              <ListRow icon={Gauge} symbol="speedometer" label={pages.quality} subtitle={call.qualityReason}
                disclosure onPress={() => show('quality')} />
              <ListRow icon={Signal} symbol="antenna.radiowaves.left.and.right" label={pages.savings}
                subtitle={savings[call.savings ?? 'off']} disclosure onPress={() => show('savings')} />
              {call.source !== 'screen' && <>
                <Blur actions={actions} call={call} />
                {features.share && call.canShare && call.mediaV2 && call.phase === 'active' && <ListRow icon={MonitorUp}
                  symbol="rectangle.on.rectangle" label={pages.share} disclosure onPress={() => show('share')} />}
              </>}
            </>}
          </>}
          {page === 'stats' && <Statistics stats={call.stats} />}
          {page === 'quality' && <>
            <Choices<Quality> choices={quality} selected={call.quality ?? 'auto'} choose={actions.quality} />
            <AppText variant="caption" tone="secondary" style={styles.note}>
              {call.qualityReason}. Выбор действует до конца звонка. В режиме «Авто» камера и экран могут передавать
              до 120 кадров/с при битрейте до 50 Мбит/с. Качество зависит от устройства и сети.
            </AppText>
          </>}
          {page === 'savings' && <Traffic actions={actions} call={call} />}
          {page === 'share' && <View style={styles.section}>
            <AppText variant="callout">Камера выключится. Собеседник сможет увидеть уведомления и личные данные. Откройте только то, что хотите показать.</AppText>
            <AppText variant="callout" tone="secondary">После согласия собеседника выберите экран. Системный звук не передаётся.</AppText>
            <Action label="Запросить просмотр" disabled={!call.canShare || call.phase !== 'active'}
              onPress={() => { actions.share(); close() }} />
          </View>}
        </ScrollView>
      </View>
    </View>
  </Layer>
}

const styles = StyleSheet.create({
  backdrop: { flex: 1, alignItems: 'center', justifyContent: 'center', paddingHorizontal: space.md,
    backgroundColor: 'rgba(0,0,0,.42)' },
  menu: { width: '100%', maxWidth: 410, maxHeight: '100%', borderWidth: StyleSheet.hairlineWidth,
    borderRadius: radius.panel, paddingVertical: space.sm, overflow: 'hidden' },
  section: { padding: space.lg, gap: space.md },
  row: { flexDirection: 'row', flexWrap: 'wrap', justifyContent: 'space-between', gap: space.xs },
  note: { padding: space.md },
})
