import { randomUUID } from 'expo-crypto'
import { Mic, MicOff, Phone, PhoneOff, SwitchCamera, Video, VideoOff, Volume2, X } from 'lucide-react-native'
import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'
import { Alert, AppState, Linking, Platform, Pressable, StyleSheet, View, useWindowDimensions } from 'react-native'
import { useSafeAreaInsets } from 'react-native-safe-area-context'
import type { Chat } from '../../api/chat'
import { api } from '../../api/transport'
import { credentials } from '../../platform/credentials'
import { voice } from '../../platform/voice'
import { Avatar } from '../../ui/Avatar'
import { AppText, IconButton, StatusText } from '../../ui/controls'
import { layout, space } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { DarkSurface, useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { Label, Note, Option, Section } from '../groups/controls'
import { browserCalls, browserVideoSupported } from './browser'
import { callable, duration, type Calls, type CallState, type CallStatus } from './model'
import { nativeCalls } from './native'
import { VideoStage } from './VideoStage'

type Controller = CallState & { actions: Calls; dismiss: () => void; videoCalls: boolean }
const Context = createContext<Controller | null>(null)

export function CallProvider({ children }: { children: ReactNode }) {
  const { session, callRevision, chats, videoCalls: pilot } = useChats()
  const videoCalls = pilot && (Platform.OS !== 'web' || browserVideoSupported())
  const sessionId = session.session_id
  const supported = callRevision > 0
  const [state, set] = useState<CallState>({})
  const report = useCallback((next: CallState) => {
    set(previous => next.notice || next.call ? next : { ...next, notice: previous.notice })
  }, [])
  const actions = useMemo(() => !supported ? undefined : Platform.OS === 'web'
    ? browserCalls(api, sessionId, randomUUID, report)
    : voice && nativeCalls(voice, api, credentials.origin(), sessionId, randomUUID, report, { Alert, AppState }),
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
  const value = useMemo(() => actions ? { ...state, actions, dismiss, videoCalls } : null,
    [state, actions, dismiss, videoCalls])
  return <Context.Provider value={value}>
    <CallBar />
    {children}
  </Context.Provider>
}

export function useDial(chat?: Chat) {
  const controller = useContext(Context)
  if (!controller || controller.call || !chat || !callable(chat)) return
  return {
    audio: () => controller.actions.dial(chat),
    video: controller.videoCalls ? () => controller.actions.dial(chat, true) : undefined,
  }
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

function Handset({ accept, video, onPress, label, compact }: {
  accept?: boolean; video?: boolean; onPress: () => void; label: string; compact: boolean
}) {
  const { colors } = useTheme()
  const backgroundColor = accept ? colors.accent : colors.text
  const color = accept ? colors.onAccent : colors.canvas
  return <Pressable accessibilityLabel={label} accessibilityRole="button" onPress={onPress}
    style={({ pressed }) => [layout.icon, { backgroundColor, opacity: pressed ? .72 : 1 },
      !compact && { width: 'auto', paddingHorizontal: space.lg, flexDirection: 'row', gap: space.sm }]}>
    <SymbolIcon icon={video ? Video : accept ? Phone : PhoneOff}
      symbol={video ? 'video.fill' : accept ? 'phone.fill' : 'phone.down.fill'}
      size={20} color={color} />
    {!compact && <AppText variant="headline" style={{ color }}>{label}</AppText>}
  </Pressable>
}

function Controls({ call, actions, compact }: { call: CallStatus; actions: Calls; compact: boolean }) {
  const showAudio = call.phase === 'active' || call.phase === 'reconnecting'
  const sending = !!call.camera && call.camera !== 'off'
  const invite = call.phase === 'incoming' && call.requestedVideo
  return <>
    {invite && <Handset compact={compact} video accept onPress={() => actions.answer(true)} label="Ответить с видео" />}
    {call.phase === 'incoming' && <Handset compact={compact} accept onPress={() => actions.answer(false)}
      label={invite ? 'Ответить голосом' : 'Принять'} />}
    {call.audioFallback && actions.audioOnly &&
      <Handset compact={compact} accept onPress={actions.audioOnly} label="Позвонить голосом" />}
    {showAudio && <>
      {actions.play && call.playbackBlocked &&
        <IconButton icon={Volume2} label="Включить звук" onPress={actions.play} />}
      {actions.speaker && <IconButton icon={Volume2} symbol="speaker.wave.2.fill" selected={call.speaker}
        label="Громкая связь" onPress={actions.speaker} />}
      <IconButton icon={call.muted ? MicOff : Mic} symbol={call.muted ? 'mic.slash.fill' : 'mic.fill'}
        label={call.muted ? 'Включить микрофон' : 'Выключить микрофон'} selected={call.muted} onPress={actions.mute} />
    </>}
    {(sending || (call.videoEnabled && showAudio)) &&
      <IconButton icon={sending ? Video : VideoOff} symbol={sending ? 'video.fill' : 'video.slash.fill'}
        label={sending ? 'Выключить камеру' : 'Включить камеру'} selected={sending}
        disabled={!sending && call.phase !== 'active'} onPress={actions.camera} />}
    {sending && call.camera !== 'paused' && <IconButton icon={SwitchCamera} symbol="camera.rotate.fill"
      label="Сменить камеру" onPress={actions.flip} />}
    <Handset compact={compact} onPress={actions.end}
      label={call.audioFallback ? 'Отмена' : call.phase === 'incoming' ? 'Отклонить' : 'Завершить звонок'} />
  </>
}

function status(call: CallStatus) {
  if (call.audioFallback) return 'Позвонить голосом?'
  if (call.phase === 'incoming' && call.requestedVideo) return 'Входящий видеозвонок'
  if (call.phase === 'permission' && call.requestedVideo) return 'Доступ к камере и микрофону…'
  if (call.playbackBlocked) return 'Включите звук'
  if (call.phase !== 'active') return phases[call.phase]
  if (call.camera === 'requested') return 'Ожидаем согласия на видео…'
  if (call.remoteCamera === 'paused') return 'Видео собеседника на паузе'
  if (call.muted) return 'Микрофон выключен'
  return phases.active
}

function Notices({ call, actions }: { call: CallStatus; actions: Calls }) {
  const { colors } = useTheme()
  if (call.remoteCamera === 'requested') return <View style={styles.notice}>
    <AppText accessibilityRole="alert" variant="callout" style={{ textAlign: 'center' }}>
      Собеседник предлагает видео. Ваша камера останется выключенной.
    </AppText>
    <View style={styles.choices}>
      <Pressable accessibilityRole="button" onPress={() => actions.receive(true)}
        style={[styles.choice, { backgroundColor: colors.accent }]}>
        <AppText variant="callout" tone="onAccent">Показать видео</AppText>
      </Pressable>
      <Pressable accessibilityRole="button" onPress={() => actions.receive(false)} style={styles.choice}>
        <AppText variant="callout">Остаться на аудио</AppText>
      </Pressable>
    </View>
  </View>
  if (!call.videoNotice) return null
  return <StatusText variant="callout" style={styles.message}>{call.videoNotice}</StatusText>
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
  const invite = call?.phase === 'incoming' && call.requestedVideo
  const compact = inside || width / fontScale < (invite ? 840 : 630)
  const title = chat?.title || call?.title || 'SimpleChat'
  const caption = call && status(call)
  const timer = call?.connectedAt != null && <Elapsed started={call.connectedAt} />
  const notices = call && <Notices call={call} actions={actions} />
  if (call && (call.localStream || (call.camera && call.camera !== 'off') ||
    call.remoteCamera === 'on' || call.remoteCamera === 'paused')) {
    if (inside) return null
    return <DarkSurface><VideoStage call={call} chat={chat} title={title} notices={notices}
      status={<><AppText variant="caption" tone="secondary" numberOfLines={2} style={{ flexShrink: 1 }}
        accessibilityLiveRegion="polite">{caption}</AppText>{timer}</>}
      controls={<Controls call={call} compact actions={actions} />} /></DarkSurface>
  }
  return <View style={[styles.bar, { paddingTop: inside ? 0 : top, borderColor: colors.divider,
    backgroundColor: colors.surface, paddingLeft: left, paddingRight: right }]}>
    <View testID="call-bar" style={[styles.row, invite && !compact && { maxWidth: 840 }]}>
      {call ? <>
        {!inside && width >= 390 && <Avatar name={title} size={38} chat={chat} />}
        <View style={{ flex: 1, minWidth: 0 }}>
          <AppText variant="headline" numberOfLines={1}>{title}</AppText>
          <View style={{ flexDirection: 'row', gap: space.xs, flexWrap: 'wrap' }}>
            <AppText accessibilityLiveRegion="polite" accessibilityLabel={title + ', ' + caption}
              role={call.phase === 'incoming' ? 'alert' : 'status'} variant="caption"
              tone={call.phase === 'incoming' ? 'accent' : 'secondary'}>
              {caption}
            </AppText>
            {timer}
          </View>
        </View>
        <Controls call={call} compact={compact} actions={actions} />
      </> : <>
        <StatusText variant="callout" style={{ flex: 1 }}>{notice!}</StatusText>
        <IconButton label="Скрыть уведомление о звонке" icon={X} symbol="xmark" onPress={dismiss} />
      </>}
    </View>
    {notices}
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
      <Label>{controller.videoCalls ? 'Звонки' : 'Аудиозвонки'}</Label>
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
  notice: { alignItems: 'center', padding: space.sm, gap: space.sm },
  choices: { flexDirection: 'row', flexWrap: 'wrap', justifyContent: 'center', gap: space.xs },
  choice: { minHeight: 44, paddingHorizontal: space.sm, justifyContent: 'center', borderRadius: 22 },
  message: { textAlign: 'center', paddingHorizontal: space.md, paddingBottom: space.sm },
})
