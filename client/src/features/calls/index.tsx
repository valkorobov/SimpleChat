import { randomUUID } from 'expo-crypto'
import { Mic, MicOff, Phone, PhoneOff, Volume2, X } from 'lucide-react-native'
import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'
import { Linking, Platform, Pressable, StyleSheet, View, useWindowDimensions } from 'react-native'
import { useSafeAreaInsets } from 'react-native-safe-area-context'
import type { Chat } from '../../api/chat'
import { api } from '../../api/transport'
import { credentials } from '../../platform/credentials'
import { voice } from '../../platform/voice'
import { Avatar } from '../../ui/Avatar'
import { AppText, IconButton, StatusText } from '../../ui/controls'
import { layout, space } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { Label, Note, Option, Section } from '../groups/controls'
import { browserCalls } from './browser'
import { callable, duration, type Calls, type CallState, type CallStatus } from './model'
import { nativeCalls } from './native'

type Controller = CallState & { actions: Calls; dismiss: () => void }
const Context = createContext<Controller | null>(null)

export function CallProvider({ children }: { children: ReactNode }) {
  const { session, callRevision, chats } = useChats()
  const sessionId = session.session_id
  const supported = callRevision > 0
  const [state, set] = useState<CallState>({})
  const report = useCallback((next: CallState) => {
    set(previous => next.notice || next.call ? next : { ...next, notice: previous.notice })
  }, [])
  const actions = useMemo(() => !supported ? undefined : Platform.OS === 'web'
    ? browserCalls(api, sessionId, randomUUID, report)
    : voice && nativeCalls(voice, api, credentials.origin(), sessionId, randomUUID, report),
  [sessionId, supported, report])
  const dismiss = useCallback(() => set(previous => ({ ...previous, notice: undefined })), [])
  useEffect(() => {
    if (!actions) { set({}); return }
    return actions.start()
  }, [actions])
  useEffect(() => { actions?.refresh() }, [actions, callRevision])
  const blocked = state.call?.chatId && chats.some(chat => chat.chat_id === state.call?.chatId && chat.blocked)
  useEffect(() => { if (blocked) actions?.end() }, [blocked, actions])
  useEffect(() => {
    if (!state.notice) return
    const timeout = setTimeout(dismiss, 6500)
    return () => clearTimeout(timeout)
  }, [state.notice, dismiss])
  const value = useMemo(() => actions ? { ...state, actions, dismiss } : null, [state, actions, dismiss])
  return <Context.Provider value={value}>
    <CallBar />
    {children}
  </Context.Provider>
}

export function useDial(chat?: Chat) {
  const controller = useContext(Context)
  if (!controller || controller.call || !chat || !callable(chat)) return
  return () => controller.actions.dial(chat)
}

const phases = {
  permission: 'Доступ к микрофону…',
  incoming: 'Входящий звонок',
  ringing: 'Вызываем…',
  connecting: 'Соединяем…',
  active: 'Разговор',
  reconnecting: 'Восстанавливаем связь…',
}

function Elapsed({ started }: { started: number }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [])
  return <AppText variant="caption" tone="secondary" style={{ fontVariant: ['tabular-nums'] }}>
    {duration((now - started) / 1000)}
  </AppText>
}

function Handset({ accept, onPress, label, compact }: {
  accept?: boolean; onPress: () => void; label: string; compact: boolean
}) {
  const { colors } = useTheme()
  const backgroundColor = accept ? colors.accent : colors.text
  const color = accept ? colors.onAccent : colors.canvas
  return <Pressable accessibilityLabel={label} accessibilityRole="button" onPress={onPress}
    style={({ pressed }) => [layout.icon, { backgroundColor, opacity: pressed ? .72 : 1 },
      !compact && { width: 'auto', paddingHorizontal: space.lg, flexDirection: 'row', gap: space.sm }]}>
    <SymbolIcon icon={accept ? Phone : PhoneOff} symbol={accept ? 'phone.fill' : 'phone.down.fill'}
      size={20} color={color} />
    {!compact && <AppText variant="headline" style={{ color }}>{label}</AppText>}
  </Pressable>
}

function Controls({ call, actions, compact }: { call: CallStatus; actions: Calls; compact: boolean }) {
  const showAudio = call.phase === 'active' || call.phase === 'reconnecting'
  return <>
    {call.phase === 'incoming' && <Handset compact={compact} accept onPress={actions.answer} label="Принять" />}
    {showAudio && <>
      {actions.play && call.playbackBlocked &&
        <IconButton icon={Volume2} label="Включить звук" onPress={actions.play} />}
      {actions.speaker && <IconButton icon={Volume2} symbol="speaker.wave.2.fill" selected={call.speaker}
        label="Громкая связь" onPress={actions.speaker} />}
      <IconButton icon={call.muted ? MicOff : Mic} symbol={call.muted ? 'mic.slash.fill' : 'mic.fill'}
        label={call.muted ? 'Включить микрофон' : 'Выключить микрофон'} selected={call.muted} onPress={actions.mute} />
    </>}
    <Handset compact={compact} onPress={actions.end}
      label={call.phase === 'incoming' ? 'Отклонить' : 'Завершить звонок'} />
  </>
}

// A persistent row leaves the composer and navigation usable. A browser
// dialog makes the rest of the DOM inert, so expose the same actions inside.
export function CallBar({ inside = false }: { inside?: boolean }) {
  const controller = useContext(Context)
  const { colors } = useTheme()
  const { top, left, right } = useSafeAreaInsets()
  const { width, fontScale } = useWindowDimensions()
  const { chats } = useChats()
  if (!controller || (!controller.call && !controller.notice)) return null
  const { call, actions, notice, dismiss } = controller
  const chat = call && chats.find(row => row.chat_id === call.chatId)
  const compact = inside || width / fontScale < 630
  const title = chat?.title || call?.title || 'SimpleChat'
  return <View style={[styles.bar, { paddingTop: inside ? 0 : top, borderColor: colors.divider,
    backgroundColor: colors.surface, paddingLeft: left, paddingRight: right }]}>
    <View testID="call-bar" style={styles.row}>
      {call ? <>
        {!inside && width >= 360 && <Avatar name={title} size={38} chat={chat} />}
        <View style={{ flex: 1, minWidth: 0 }}>
          <AppText variant="headline" numberOfLines={1}>{title}</AppText>
          <View style={{ flexDirection: 'row', gap: space.xs, flexWrap: 'wrap' }}>
            <AppText accessibilityLiveRegion="polite" accessibilityLabel={title + ', ' + phases[call.phase]}
              role={call.phase === 'incoming' ? 'alert' : 'status'} variant="caption"
              tone={call.phase === 'incoming' ? 'accent' : 'secondary'}>
              {call.playbackBlocked ? 'Включите звук' : call.phase === 'active' && call.muted
                ? 'Микрофон выключен' : phases[call.phase]}
            </AppText>
            {call.connectedAt != null && <Elapsed started={call.connectedAt} />}
          </View>
        </View>
        <Controls call={call} compact={compact} actions={actions} />
      </> : <>
        <StatusText variant="callout" style={{ flex: 1 }}>{notice!}</StatusText>
        <IconButton label="Скрыть уведомление о звонке" icon={X} symbol="xmark" onPress={dismiss} />
      </>}
    </View>
  </View>
}

const descriptions = {
  disabled: 'Для звонков нужен доступ к микрофону. На этом устройстве звонки пока выключены.',
  checking: 'Проверяем настройки звонков…',
  enabled: 'Входящие звонки доступны и на заблокированном экране.',
  foreground: 'Звонки доступны только в открытом приложении. На заблокированном экране вызовы пока не появятся.',
  blocked: 'Разрешите SimpleChat использовать микрофон в настройках iOS.',
  failed: 'Не удалось обновить настройки звонков. Проверьте подключение.',
}

export function CallSettings() {
  const controller = useContext(Context)
  const [unavailable, setUnavailable] = useState(false)
  if (!controller?.device || !controller.actions.configure) return null
  const { device, call, actions } = controller
  const enabled = device === 'enabled' || device === 'foreground'
  return <Section>
    <View style={{ gap: space.sm, padding: space.md }}>
      <Label>Аудиозвонки</Label>
      <Note>{descriptions[device]}</Note>
      {device === 'blocked' && unavailable &&
        <Note>Откройте настройки iOS, выберите SimpleChat и включите микрофон.</Note>}
    </View>
    {!call && device !== 'checking' &&
      <Option icon={Phone} symbol="phone" label={device === 'blocked' ? 'Открыть настройки микрофона'
        : enabled ? 'Отключить звонки на устройстве' : 'Включить звонки на устройстве'}
        onPress={() => device === 'blocked'
          ? void Linking.openSettings().catch(() => setUnavailable(true)) : actions.configure?.(!enabled)} />}
    {!call && device === 'failed' && <Option icon={PhoneOff} symbol="phone.down"
      label="Отключить звонки на устройстве" onPress={() => actions.configure?.(false)} />}
  </Section>
}

const styles = StyleSheet.create({
  bar: { borderBottomWidth: StyleSheet.hairlineWidth },
  row: { ...layout.row, gap: space.sm, padding: space.sm, alignSelf: 'center', width: '100%', maxWidth: 680 },
})
