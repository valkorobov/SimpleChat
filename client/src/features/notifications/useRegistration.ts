import AsyncStorage from '@react-native-async-storage/async-storage'
import { isDevice } from 'expo-device'
import * as Network from 'expo-network'
import * as Notifications from 'expo-notifications'
import { useEffect, useRef, useState } from 'react'
import { Alert, AppState } from 'react-native'
import { api, ApiError } from '../../api/transport'
import { credentials } from '../../platform/credentials'
import { pushPreviews, type PreviewState } from '../../platform/pushPreviews'
import { pushPermissionCheck, type PushPermission } from '../../sync/push'
import { pushRegistration } from '../../sync/pushRegistration'

type Status = 'checking' | 'unavailable' | 'ask' | 'blocked' | 'enabled' | 'legacy' | 'failed' | 'unconfigured'
type Preview = boolean | 'unsupported' | 'error'
type SyncRequest = { ask?: boolean; token?: string; restore?: boolean }
const notice = 'simplechat.push.preview-notice.v1'

function permissionState(permission: Notifications.NotificationPermissionsStatus): PushPermission {
  const ios = permission.ios?.status
  if (permission.granted || ios === Notifications.IosAuthorizationStatus.PROVISIONAL ||
    ios === Notifications.IosAuthorizationStatus.EPHEMERAL) return 'allowed'
  if (ios === Notifications.IosAuthorizationStatus.DENIED) return 'blocked'
  return ios === Notifications.IosAuthorizationStatus.NOT_DETERMINED || permission.canAskAgain ? 'ask' : 'blocked'
}

export function useRegistration(id: string, accountId: string) {
  const [status, setStatus] = useState<Status>('checking')
  const [preview, showPreview] = useState<Preview>()
  const sync = useRef<(request: SyncRequest) => void>(() => {})
  const toggle = useRef<(enabled: boolean) => void>(() => {})

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    const active = () => !signal.aborted && api.current()?.session_id === id
    const registration = pushRegistration(
      body => api.request<void>('/notifications/device', { sessionId: id, method: 'PUT', body, signal }),
      () => api.request<void>('/notifications/device', { sessionId: id, method: 'DELETE', signal }),
    )
    const checkPermission = pushPermissionCheck(
      () => Notifications.getPermissionsAsync().then(permissionState),
      () => Notifications.requestPermissionsAsync({
        ios: { allowAlert: true, allowSound: true, allowBadge: false },
      }).then(permissionState),
      () => active() && AppState.currentState === 'active',
    )
    let preference: PreviewState | undefined
    let queue = Promise.resolve()
    let explained = false

    function loadPreference() {
      try {
        preference = pushPreviews?.activate(accountId, id, credentials.origin()) ??
          { supported: false, enabled: false }
        showPreview(preference.supported ? preference.enabled : 'unsupported')
      } catch {
        preference = undefined
        showPreview('error')
      }
    }

    function change(enabled: boolean) {
      if (!active() || !pushPreviews) return
      try {
        // Remove the key immediately, even while a previous PUT is in flight.
        preference = pushPreviews.setEnabled(id, enabled)
        showPreview(preference.enabled)
        schedule()
      } catch {
        Alert.alert('Не удалось изменить настройку превью', 'Попробуйте ещё раз после разблокировки устройства.')
      }
    }

    async function explain() {
      if (explained || !preference?.enabled || AppState.currentState !== 'active') return
      const seen = await AsyncStorage.getItem(notice).catch(() => null)
      if (!active() || !preference?.enabled || AppState.currentState !== 'active') return
      explained = true
      if (seen) return
      Alert.alert('Превью уведомлений включены',
        'Имена и текст сообщений могут быть видны на заблокированном экране. Превью можно отключить в настройках уведомлений SimpleChat.',
        [{ text: 'Скрыть превью', onPress: () => change(false) }, { text: 'Оставить включёнными' }])
      void AsyncStorage.setItem(notice, '1').catch(() => {})
    }

    async function update({ ask, token: replacement, restore }: SyncRequest) {
      if (!active()) return
      if (restore || !preference) loadPreference()
      if (!isDevice) { setStatus('unavailable'); return }
      const permission = await checkPermission(ask)
      if (!active()) return
      if (permission !== 'allowed') {
        setStatus(permission)
        // Keep the link to iOS Settings visible even when the server is offline.
        if (permission === 'blocked') await registration.unregister().catch(() => {})
        return
      }
      const token = replacement ?? (await Notifications.getDevicePushTokenAsync()).data
      if (!active()) return
      if (typeof token !== 'string') throw new Error('invalid_token')
      const key = preference?.enabled ? preference.publicKey : undefined
      const supported = await registration.register(token, key, restore)
      if (!active()) return
      setStatus(supported ? 'enabled' : 'legacy')
      if (supported && key) await explain()
    }

    function schedule(request: SyncRequest = {}) {
      if (!active()) return
      if (request.ask) setStatus('checking')
      queue = queue.then(() => update(request)).catch(reason => {
        if (active()) setStatus(reason instanceof ApiError && reason.code === 'push_unavailable' ? 'unconfigured' : 'failed')
      })
    }

    sync.current = schedule
    toggle.current = change
    const tokens = Notifications.addPushTokenListener(token => {
      if (token.type === 'ios' && typeof token.data === 'string') schedule({ token: token.data })
    })
    const app = AppState.addEventListener('change', state => { if (state === 'active') schedule() })
    let online = true
    const network = Network.addNetworkStateListener(state => {
      const connected = state.isConnected !== false && state.isInternetReachable !== false
      if (!online && connected) schedule()
      online = connected
    })
    schedule()
    return () => { controller.abort(); tokens.remove(); app.remove(); network.remove() }
  }, [id, accountId])

  return {
    status, preview, sync: (ask?: boolean) => sync.current({ ask }), setPreview: (value: boolean) => toggle.current(value),
    // Logout can detach the device before the server fails to revoke the session.
    restore: () => sync.current({ restore: true }),
  }
}
