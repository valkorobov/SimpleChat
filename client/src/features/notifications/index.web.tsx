import { Bell, BellOff, RefreshCw, ShieldCheck } from 'lucide-react-native'
import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react'
import { View, type ViewInstance } from 'react-native'
import type { WebEvents } from '../../api/webPush'
import { AppText } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import { CallSettings } from '../calls'
import { useChats } from '../chatContext'
import { Confirmation, Label, Note, Option } from '../groups/controls'
import { useWebNavigation } from './webNavigation'
import { webNotifications, type Settings } from './webRegistration'

const descriptions = {
  checking: 'Проверяем настройки браузера…',
  install: 'Добавьте SimpleChat на экран «Домой» и откройте приложение с этого экрана.',
  unsupported: 'Этот браузер не поддерживает фоновые уведомления. Попробуйте открыть SimpleChat по HTTPS в другом браузере.',
  blocked: 'Уведомления заблокированы. Разрешите их в настройках сайта в браузере и повторите проверку.',
  unconfigured: 'Фоновые уведомления в браузере пока недоступны на этом сервере.',
  off: 'Получайте сообщения и другие уведомления даже при закрытых вкладках. Имена и текст будут скрыты.',
  updating: 'Обновляем подписку…',
  enabled: 'Уведомления включены для этого аккаунта в этом браузере.',
  renew: 'Чтобы продолжить получать уведомления, обновите подписку в браузере.',
  failed: 'Не удалось обновить настройки уведомлений. Проверьте подключение и повторите попытку.',
  disabling: 'Отключаем уведомления. Если связи нет, завершим при подключении.',
  hiding: 'Превью скрыты. Обновим настройки сервера при подключении.',
  waiting: 'Изменения сохранены в браузере. Обновим настройки сервера при подключении.',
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

const categories: [keyof WebEvents, string][] = [
  ['message', 'Сообщения'], ['membership', 'Изменения состава групп'],
  ['incoming_call', 'Входящие звонки'], ['security', 'События безопасности'],
]

function Toggle({ label, checked, onChange }: { label: string; checked: boolean; onChange?: () => void }) {
  const { colors } = useTheme()
  return <button type="button" role="switch" aria-label={label} aria-checked={checked}
    aria-disabled={!onChange} onClick={onChange}
    style={{ display: 'flex', alignItems: 'center', textAlign: 'left', width: '100%', minHeight: 44,
      background: 'transparent', border: 0, padding: 0, gap: space.md, borderRadius: 8,
      cursor: onChange ? 'pointer' : 'default', opacity: onChange ? 1 : .65 }}>
    <AppText style={{ flex: 1 }}>{label}</AppText>
    <span style={{ display: 'block', flexShrink: 0, boxSizing: 'border-box', borderRadius: 16,
      padding: 3, width: 48, height: 28, background: checked ? colors.accent : colors.secondary }}>
      <span style={{ display: 'block', borderRadius: '50%', width: 22, height: 22,
        background: colors.surface, marginLeft: checked ? 20 : 0 }} />
    </span>
  </button>
}

function Categories({ events }: { events: WebEvents }) {
  const { status, setEvents, calls, disable } = useContext(Context)!
  const [confirm, setConfirm] = useState(false)
  const cancel = useRef<ViewInstance>(null)
  useEffect(() => { if (confirm) cancel.current?.focus() }, [confirm])
  const change = (key: keyof WebEvents) => {
    const next = { ...events, [key]: !events[key] }
    if (status === 'enabled' && !Object.values(next).some(Boolean)) setConfirm(true)
    else setEvents?.(next)
  }
  if (confirm && disable && status === 'enabled') {
    return <Confirmation label="Отключить все уведомления" cancelRef={cancel}
      detail="Это последняя категория. Отключить уведомления в этом браузере?"
      cancel={() => setConfirm(false)} onPress={() => { setConfirm(false); disable() }} />
  }
  return <View>
    {categories.map(([key, label]) => {
      if (key === 'incoming_call' && calls === 'disabled' && !events[key]) return null
      const editable = setEvents && (key !== 'incoming_call' || calls === 'available' || events[key])
      return <Toggle key={key} label={label} checked={events[key]} onChange={editable ? () => change(key) : undefined} />
    })}
    {!Object.values(events).some(Boolean) && <Note>Выберите хотя бы одну категорию.</Note>}
    {calls === 'update' && <Note>Чтобы получать звонки, закройте все вкладки SimpleChat и откройте приложение снова.</Note>}
    {calls === 'disabled' && events.incoming_call &&
      <Note>Фоновые звонки приостановлены на сервере. Ваш выбор сохранён.</Note>}
    {calls === 'available' && events.incoming_call &&
      <Note>Нажмите на уведомление о звонке, чтобы открыть SimpleChat и ответить.</Note>}
  </View>
}

export function NotificationSettings() {
  const { show } = useChats()
  const { status, preview, enable, disable, setPreview, retry, events } = useContext(Context)!
  return <View style={{ gap: space.md }}>
    <Label>В этом браузере</Label>
    <AppText accessibilityLiveRegion="polite" role="status" tone="secondary" variant="callout">
      {descriptions[status]}
    </AppText>
    {events && <Categories events={events} />}
    {enable && <Option icon={Bell} label={status === 'renew' ? 'Обновить подписку' : 'Включить уведомления'} onPress={enable} />}
    {preview !== undefined && <>
      <Toggle label="Показывать превью" checked={preview} onChange={setPreview ? () => setPreview(!preview) : undefined} />
      <Note>Имена и текст сообщений могут быть видны на заблокированном экране.</Note>
    </>}
    {disable && <Option icon={BellOff} label="Отключить уведомления" onPress={disable} />}
    {['failed', 'blocked', 'unconfigured', 'disabling', 'hiding', 'waiting'].includes(status) &&
      <Option icon={RefreshCw} label="Повторить проверку" onPress={retry} />}
    <Note>Уведомления отдельного чата можно отключить в сведениях о нём. События безопасности останутся в журнале.</Note>
    <Option icon={ShieldCheck} label="Журнал безопасности" onPress={() => show('journal')} />
    <CallSettings />
  </View>
}
