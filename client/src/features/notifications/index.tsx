import * as Notifications from 'expo-notifications'
import { useRouter } from 'expo-router'
import { Bell, RefreshCw, Settings } from 'lucide-react-native'
import { createContext, useContext, useEffect, useState, type ReactNode } from 'react'
import { Linking, Switch, View } from 'react-native'
import { getSecurityEvent } from '../../api/security'
import { decodePush, decodeRoomPush } from '../../sync/push'
import { roomLinks } from '../../platform/roomPath'
import { AppText } from '../../ui/controls'
import { layout, space } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { CallSettings } from '../calls'
import { ActivitySettings, personalPilot } from '../groupCalls/activities'
import { GroupContext } from '../groupCalls/context'
import { callActivities } from '../../platform/callActivities'
import { Label, Note, Option, Section } from '../groups/controls'
import { SettingsGroup } from '../settings/Group'
import { useRegistration } from './useRegistration'

const descriptions = {
  checking: 'Проверяем разрешение iOS…', unavailable: 'Для уведомлений нужен физический iPhone или iPad.',
  ask: 'Разрешите iOS показывать уведомления о сообщениях, составе групп и входах в аккаунт.',
  blocked: 'Уведомления отключены в настройках iOS.', enabled: 'Уведомления включены.',
  legacy: 'Уведомления включены. Для превью и уведомлений о составе групп нужно обновить сервер.',
  failed: 'Не удалось обновить настройки уведомлений. Проверьте подключение.',
  unconfigured: 'На этом сервере доставка уведомлений пока не настроена.',
}
const Context = createContext<ReturnType<typeof useRegistration> | null>(null)

export function NotificationProvider({ children }: { children: ReactNode }) {
  const { session, reloadChats, show, checkPush } = useChats()
  const id = session.session_id
  const router = useRouter()
  const registration = useRegistration(id, session.profile.account_id)

  useEffect(() => {
    let latest: string | undefined
    let pending: AbortController | undefined
    async function open(response: Notifications.NotificationResponse) {
      const { request } = response.notification
      if (request.identifier === latest || response.actionIdentifier !== Notifications.DEFAULT_ACTION_IDENTIFIER) return
      latest = request.identifier
      Notifications.clearLastNotificationResponse()
      const { trigger } = request
      const payload = trigger && 'payload' in trigger && trigger.type === 'push' ? trigger.payload : null
      const hint = decodeRoomPush(payload) ?? decodePush(payload)
      if (!hint) return
      pending?.abort()
      pending = new AbortController()
      const { signal } = pending
      try {
        if (hint.kind === 'room') {
          show(null)
          roomLinks.set({ id: hint.id })
        } else if (hint.kind === 'security') {
          const event = await getSecurityEvent(id, hint.eventId, signal)
          if (!signal.aborted && event.id === hint.eventId) show({ eventId: event.id })
        } else if (await checkPush(hint, signal) && !signal.aborted) {
          show(null)
          router.navigate('/chats/' + hint.chatId)
        }
      } catch { /* A revoked or expired event never opens a cached screen. */ }
      if (!signal.aborted) reloadChats()
    }
    const taps = Notifications.addNotificationResponseReceivedListener(open)
    const incoming = Notifications.addNotificationReceivedListener(() => reloadChats())
    const initial = Notifications.getLastNotificationResponse()
    if (initial) void open(initial)
    return () => { pending?.abort(); taps.remove(); incoming.remove() }
  }, [id, reloadChats, show, router, checkPush])
  return <Context.Provider value={registration}>{children}</Context.Provider>
}

export function useNotificationRecovery() {
  return useContext(Context)?.restore
}

export function NotificationSettings() {
  const { status, sync, preview, setPreview } = useContext(Context)!
  const { colors } = useTheme()
  const [settingsError, setSettingsError] = useState(false)
  return <View style={{ gap: 12 }}>
    <Section>
    <View style={{ gap: space.sm, padding: space.md }}>
      <Label>Уведомления iOS</Label>
      <Note>{descriptions[status]}</Note>
    </View>
    {status === 'ask' && <Option icon={Bell} symbol="bell" label="Разрешить уведомления" onPress={() => sync(true)} />}
    {(status === 'failed' || status === 'unconfigured') &&
      <Option icon={RefreshCw} symbol="arrow.clockwise" label="Повторить" onPress={() => sync(true)} />}
    {(status === 'enabled' || status === 'blocked' || status === 'legacy') &&
      <Option icon={Settings} symbol="gearshape" label="Открыть настройки iOS" onPress={() => {
        setSettingsError(false)
        void Linking.openSettings().catch(() => setSettingsError(true))
      }} />}
    </Section>
    {settingsError && <Note>Не удалось открыть настройки. Откройте настройки iOS и выберите SimpleChat в разделе «Уведомления».</Note>}
    {preview === 'unsupported' ? <Note>В этой версии приложения или iOS доступны только уведомления без подробностей.</Note>
      : preview === 'error' ? <SettingsGroup note="Не удалось прочитать настройку превью на этом устройстве.">
        <Option icon={RefreshCw} symbol="arrow.clockwise" label="Проверить настройку превью" onPress={() => sync()} />
      </SettingsGroup>
      : preview !== undefined && <SettingsGroup note={preview
        ? 'Имена, названия чатов и текст сообщений могут быть видны на заблокированном экране.'
        : 'Новые уведомления на этом устройстве будут без подробностей. Уже полученные уведомления могут сохраниться.'}>
        <View style={[layout.row, { paddingHorizontal: space.md, paddingVertical: space.sm }]}>
          <AppText style={{ flex: 1 }}>Показывать превью</AppText>
          <Switch accessibilityLabel="Показывать превью" value={preview} onValueChange={setPreview}
            trackColor={{ true: colors.accent }} />
        </View>
      </SettingsGroup>}
    <CallSettings />
    <CallActivitySettings />
    <Note>Уведомления отдельного чата можно выключить в его настройках. Оповещения о входе в аккаунт останутся включены.</Note>
  </View>
}

function CallActivitySettings() {
  const settings = useContext(ActivitySettings)
  const rooms = useContext(GroupContext)
  const { colors } = useTheme()
  if (!callActivities || !settings) return null
  const { available, values, busy, change, error } = settings
  const options = [
    { key: 'group', label: 'Звонки на экране блокировки', show: true },
    { key: 'admission', label: 'Ожидание допуска в звонок', show: rooms?.config?.call_activities || values?.admission },
    { key: 'personal', label: 'Показ экрана в личном звонке', show: personalPilot },
  ] as const
  return <SettingsGroup note={error ? 'Не удалось прочитать или сохранить настройки звонков.'
    : values && !available ? 'Разрешите Live Activities для SimpleChat в настройках iOS.'
    : 'В групповых звонках и встречах по ссылке видны длительность, число участников и состояние микрофона. Имена скрыты.'}>
    {options.map(row => row.show && <View key={row.key} style={[layout.row, { paddingHorizontal: space.md, paddingVertical: space.sm }]}>
      <AppText style={{ flex: 1 }}>{row.label}</AppText>
      <Switch accessibilityLabel={row.label} value={!!values?.[row.key]} disabled={!values || busy}
        onValueChange={on => void change(row.key, on)} trackColor={{ true: colors.accent }} />
    </View>)}
  </SettingsGroup>
}
