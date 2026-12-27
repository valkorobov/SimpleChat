import { Bell, BellOff, RefreshCw, ShieldCheck } from 'lucide-react-native'
import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react'
import { View } from 'react-native'
import { AppText } from '../../ui/controls'
import { layout, space } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import { CallSettings } from '../calls'
import { useChats } from '../chatContext'
import { Label, Note, Option } from '../groups/controls'
import { useWebNavigation } from './webNavigation'
import { webNotifications, type Settings } from './webRegistration'

const descriptions = {
  checking: 'Проверяем настройки браузера…',
  install: 'Добавьте SimpleChat на экран «Домой» и откройте приложение с этого экрана.',
  unsupported: 'Этот браузер не поддерживает фоновые уведомления. Попробуйте открыть SimpleChat по HTTPS в другом браузере.',
  blocked: 'Уведомления заблокированы. Разрешите их в настройках сайта в браузере и повторите проверку.',
  unconfigured: 'Фоновые уведомления в браузере пока недоступны на этом сервере.',
  off: 'Получайте сообщения, изменения состава групп и предупреждения о входе, даже когда вкладки закрыты. Имена и текст будут скрыты.',
  updating: 'Обновляем подписку…',
  enabled: 'Уведомления включены для этого аккаунта в этом браузере.',
  renew: 'Чтобы продолжить получать уведомления, обновите подписку в браузере.',
  failed: 'Не удалось обновить настройки уведомлений. Проверьте подключение и повторите попытку.',
  disabling: 'Отключаем уведомления. Если связи нет, завершим при подключении.',
  hiding: 'Превью скрыты. Обновим настройки сервера при подключении.',
}

type Controls = Settings & { retry(): void; restore(): void }
const Context = createContext<Controls | null>(null)

export function NotificationProvider({ children }: { children: ReactNode }) {
  const { session: { session_id: id } } = useChats()
  const [settings, render] = useState<Settings>({ status: 'checking' })
  const controller = useRef<ReturnType<typeof webNotifications> | undefined>(undefined)
  const retry = useCallback(() => controller.current?.sync(), [])
  const restore = useCallback(() => controller.current?.retryLogout(), [])
  useEffect(() => {
    const current = webNotifications(id, render)
    controller.current = current
    return () => { controller.current = undefined; current.stop() }
  }, [id])
  useWebNavigation(id, retry)
  return <Context.Provider value={{ ...settings, retry, restore }}>{children}</Context.Provider>
}

export function useNotificationRecovery() {
  return useContext(Context)?.restore
}

export function NotificationSettings() {
  const { show } = useChats()
  const { colors } = useTheme()
  const { status, preview, enable, disable, setPreview, retry } = useContext(Context)!
  return <View style={{ gap: space.md }}>
    <Label>В этом браузере</Label>
    <AppText accessibilityLiveRegion="polite" role="status" tone="secondary" variant="callout">
      {descriptions[status]}
    </AppText>
    {enable && <Option icon={Bell} label={status === 'renew' ? 'Обновить подписку' : 'Включить уведомления'} onPress={enable} />}
    {preview !== undefined && <>
      <View style={layout.row}>
        <AppText style={{ flex: 1 }}>Показывать превью</AppText>
        <button type="button" role="switch" aria-label="Показывать превью" aria-checked={preview}
          aria-disabled={!setPreview} onClick={() => setPreview?.(!preview)}
          style={{ border: 0, borderRadius: 16, padding: 3, width: 48, height: 28,
            background: preview ? colors.accent : colors.secondary }}>
          <span style={{ display: 'block', borderRadius: '50%', width: 22, height: 22,
            background: colors.surface, marginLeft: preview ? 20 : 0 }} />
        </button>
      </View>
      <Note>Имена и текст сообщений могут быть видны на заблокированном экране.</Note>
    </>}
    {disable && <Option icon={BellOff} label="Отключить уведомления" onPress={disable} />}
    {['failed', 'blocked', 'unconfigured', 'disabling', 'hiding'].includes(status) &&
      <Option icon={RefreshCw} label="Повторить проверку" onPress={retry} />}
    <Note>Уведомления отдельного чата можно отключить в сведениях о нём. События безопасности останутся в журнале.</Note>
    <Option icon={ShieldCheck} label="Журнал безопасности" onPress={() => show('journal')} />
    <CallSettings />
  </View>
}
