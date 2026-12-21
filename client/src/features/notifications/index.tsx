import { isDevice } from 'expo-device'
import * as Notifications from 'expo-notifications'
import { useRouter } from 'expo-router'
import { Bell, RefreshCw, Settings } from 'lucide-react-native'
import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from 'react'
import { AppState, Linking, View } from 'react-native'
import type { components } from '../../api/generated/schema'
import { getSecurityEvent } from '../../api/security'
import { api, ApiError } from '../../api/transport'
import { decodePush, pushPermissionCheck, type PushPermission } from '../../sync/push'
import { useChats } from '../chatContext'
import { Label, Note, Option, Section } from '../groups/controls'
import { space } from '../../ui/metrics'

const descriptions = {
  checking: 'Проверяем разрешение iOS…', unavailable: 'Для уведомлений нужен физический iPhone или iPad.',
  ask: 'Разрешите iOS показывать уведомления о новых сообщениях и событиях безопасности.',
  blocked: 'Уведомления отключены в настройках iOS.', enabled: 'Уведомления включены.',
  failed: 'Не удалось обновить настройки уведомлений. Проверьте подключение.',
  unconfigured: 'На этом сервере доставка уведомлений пока не настроена.',
}
type Status = keyof typeof descriptions
const Context = createContext<{ status: Status; sync: (ask?: boolean) => void }>({ status: 'checking', sync() {} })

function permissionState(permission: Notifications.NotificationPermissionsStatus): PushPermission {
  const ios = permission.ios?.status
  if (permission.granted || ios === Notifications.IosAuthorizationStatus.PROVISIONAL ||
    ios === Notifications.IosAuthorizationStatus.EPHEMERAL) return 'allowed'
  if (ios === Notifications.IosAuthorizationStatus.DENIED) return 'blocked'
  return ios === Notifications.IosAuthorizationStatus.NOT_DETERMINED || permission.canAskAgain ? 'ask' : 'blocked'
}

export function NotificationProvider({ children }: { children: ReactNode }) {
  const { session, reloadChats, show, checkPush } = useChats()
  const [status, setStatus] = useState<Status>('checking')
  const id = session.session_id
  const router = useRouter()
  const sync = useRef<(ask?: boolean) => void>(() => {})
  useEffect(() => {
    if (!isDevice) { setStatus('unavailable'); return }
    const controller = new AbortController()
    const { signal } = controller
    let activeToken: string | null | undefined
    let queue = Promise.resolve()
    const checkPermission = pushPermissionCheck(
      () => Notifications.getPermissionsAsync().then(permissionState),
      () => Notifications.requestPermissionsAsync({
        ios: { allowAlert: true, allowSound: true, allowBadge: false },
      }).then(permissionState),
      () => !signal.aborted && AppState.currentState === 'active',
    )
    async function update(ask: boolean, replacement?: string) {
      if (signal.aborted) return
      const permission = await checkPermission(ask)
      if (signal.aborted) return
      if (permission !== 'allowed') {
        setStatus(permission)
        if (permission === 'blocked' && activeToken !== null) {
          // Keep the link to iOS Settings visible even when the server is offline.
          try {
            await api.request<void>('/notifications/device', { method: 'DELETE', sessionId: id, signal })
            activeToken = null
          } catch { /* Retry revocation on the next foreground event. */ }
        }
        return
      }
      const token = replacement ?? (await Notifications.getDevicePushTokenAsync()).data
      if (signal.aborted) return
      if (typeof token !== 'string' || !/^[0-9a-f]{32,512}$/i.test(token)) throw new Error('invalid_token')
      if (token !== activeToken) {
        const body: components['schemas']['DeviceRegistration'] = { token }
        await api.request<void>('/notifications/device', { sessionId: id, method: 'PUT', body, signal })
        activeToken = token
      }
      setStatus('enabled')
    }
    function schedule(ask = false, token?: string) {
      if (ask) setStatus('checking')
      queue = queue.then(() => update(ask, token)).catch(reason => {
        if (!signal.aborted) setStatus(reason instanceof ApiError && reason.code === 'push_unavailable' ? 'unconfigured' : 'failed')
      })
    }
    sync.current = schedule
    const tokenListener = Notifications.addPushTokenListener(token => {
      if (token.type === 'ios' && typeof token.data === 'string') schedule(false, token.data)
    })
    const app = AppState.addEventListener('change', state => { if (state === 'active') schedule() })
    schedule()
    return () => { controller.abort(); tokenListener.remove(); app.remove() }
  }, [id])

  useEffect(() => {
    let latest: string | undefined
    let pending: AbortController | undefined
    async function open(response: Notifications.NotificationResponse) {
      const { request } = response.notification
      if (request.identifier === latest || response.actionIdentifier !== Notifications.DEFAULT_ACTION_IDENTIFIER) return
      latest = request.identifier
      Notifications.clearLastNotificationResponse()
      const { trigger } = request
      const hint = decodePush(trigger && 'payload' in trigger && trigger.type === 'push' ? trigger.payload : null)
      if (!hint) return
      pending?.abort()
      pending = new AbortController()
      const { signal } = pending
      try {
        if (hint.kind === 'security') {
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
  return <Context.Provider value={{ status, sync: ask => sync.current(ask) }}>{children}</Context.Provider>
}

export function NotificationSettings() {
  const { status, sync } = useContext(Context)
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
    {(status === 'enabled' || status === 'blocked') &&
      <Option icon={Settings} symbol="gearshape" label="Открыть настройки iOS" onPress={() => {
        setSettingsError(false)
        void Linking.openSettings().catch(() => setSettingsError(true))
      }} />}
    </Section>
    {settingsError && <Note>Не удалось открыть настройки. Откройте настройки iOS и выберите SimpleChat в разделе «Уведомления».</Note>}
    <Note>Текст переписки не появится на экране блокировки. Оповещения отдельного чата можно выключить в его настройках. События безопасности останутся доступны.</Note>
  </View>
}
