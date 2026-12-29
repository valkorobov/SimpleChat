import { randomUUID } from 'expo-crypto'
import { usePathname } from 'expo-router'
import { Ellipsis, Maximize2, MonitorOff, Mic, MicOff, Phone, PhoneOff, SwitchCamera, Video, VideoOff, Volume2, X } from 'lucide-react-native'
import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useState, type ReactNode } from 'react'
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
import { ChatContext, useChats, type ChatDialog } from '../chatContext'
import { GroupProvider } from '../groupCalls'
import { GroupContext, useRoomLauncher } from '../groupCalls/context'
import { Label, Note, Option, Section } from '../groups/controls'
import { browserCalls, browserVideoSupported } from './browser'
import { callInvitations, type CallNotice } from './invitation'
import { callable, duration, type Calls, type CallState, type CallStatus } from './model'
import { nativeCalls } from './native'
import { isSettingsPanel } from '../settings/pages'
import { Mini, useMiniBounds, VideoStage } from './VideoStage'
import { CallMenu, VideoPreferences } from './CallMenu'

type Controller = CallState & { actions: Calls; dismiss: () => void; videoCalls: boolean
  mini: boolean; minimize: (value: boolean) => void; protectedView: boolean
}
const Context = createContext<Controller | null>(null)
const Invitations = createContext<{ clicks: ReturnType<typeof callInvitations>; notice?: CallNotice } | null>(null)

export function useCallInvitations() {
  return useContext(Invitations)!.clicks
}

export function CallProvider({ children }: { children: ReactNode }) {
  const chatState = useChats()
  const { session, callRevision, chats, videoCalls: pilot, dialog, show, securitySelected } = chatState
  const [mini, minimize] = useState(false)
  const videoCalls = pilot && (Platform.OS !== 'web' || browserVideoSupported())
  const sessionId = session.session_id
  const supported = callRevision > 0
  const [state, set] = useState<CallState>({})
  const [notice, notify] = useState<CallNotice>()
  const clicks = useMemo(() => callInvitations(notify), [sessionId])
  const report = useCallback((next: CallState) => {
    set(previous => next.notice || next.call ? next : { ...next, notice: previous.notice })
  }, [])
  const actions = useMemo(() => !supported ? undefined : Platform.OS === 'web'
    ? browserCalls(api, sessionId, randomUUID, report)
    : voice && nativeCalls(voice, api, credentials.origin(), sessionId, randomUUID, report, { Alert, AppState }),
  [sessionId, supported, report])
  const guardedShow = useCallback((panel: ChatDialog) => {
    if (isSettingsPanel(panel)) actions?.secure()
    show(panel)
  }, [actions, show])
  const pathname = usePathname()
  const protectedView = isSettingsPanel(dialog) || !!securitySelected ||
    pathname === '/chats/settings' || pathname === '/chats/security'
  useLayoutEffect(() => {
    if (protectedView) actions?.secure()
  }, [actions, protectedView])
  useLayoutEffect(() => () => actions?.secure(), [actions])
  const hasVideo = !!(state.call?.localStream || (state.call?.camera && state.call.camera !== 'off') ||
    state.call?.remoteCamera === 'on' || state.call?.remoteCamera === 'paused')
  useLayoutEffect(() => { if (!hasVideo) minimize(false) }, [hasVideo])
  const dismiss = useCallback(() => set(previous => ({ ...previous, notice: undefined })), [])
  useEffect(() => {
    if (!actions) { set({}); return }
    const stop = actions.start()
    const detach = clicks.ready(actions)
    return () => { detach(); stop() }
  }, [actions, clicks])
  useEffect(() => () => clicks.dismiss(), [clicks])
  useEffect(() => { actions?.refresh() }, [actions, callRevision])
  const blocked = state.call?.chatId && chats.some(chat => chat.chat_id === state.call?.chatId && chat.blocked)
  useEffect(() => { if (blocked) actions?.end() }, [blocked, actions])
  useEffect(() => {
    if (!state.notice) return
    const timeout = setTimeout(dismiss, 6500)
    return () => clearTimeout(timeout)
  }, [state.notice, dismiss])
  const value = useMemo(() => actions ? { ...state, actions, dismiss, videoCalls, mini, minimize, protectedView } : null,
    [state, actions, dismiss, videoCalls, mini, protectedView])
  const guarded = useMemo(() => ({ ...chatState, show: guardedShow }), [chatState, guardedShow])
  return <Context.Provider value={value}>
    <Invitations.Provider value={{ clicks, notice }}>
      <ChatContext.Provider value={guarded}>
        <CallBar />
        <GroupProvider personal={!!state.call} minimizePersonal={minimize} protectedView={protectedView}>{children}</GroupProvider>
      </ChatContext.Provider>
    </Invitations.Provider>
  </Context.Provider>
}

export function useCallInProgress() {
  const room = useContext(GroupContext)
  return !!useContext(Context)?.call || !!room?.busy
}

export function useDial(chat?: Chat) {
  const controller = useContext(Context)
  const room = useContext(GroupContext)
  const launch = useRoomLauncher(chat)
  if (room?.busy) return
  if (chat?.kind === 'group' && launch) return { audio: launch, video: undefined }
  if (!controller || controller.call || !chat || !callable(chat)) return
  return {
    audio: () => controller.actions.dial(chat),
    video: controller.videoCalls ? () => controller.actions.dial(chat, true) : undefined,
  }
}

// Native tabs can keep a previously visited settings screen mounted and
// show it before the router has reported the transition back to React.
export function useSharingScreen() {
  const room = useContext(GroupContext)
  return useContext(Context)?.call?.source === 'screen' || !!room?.sharing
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

function Controls({ call, actions, compact, more, expand }: {
  call: CallStatus; actions: Calls; compact: boolean; more?: () => void; expand?: () => void
}) {
  const screen = call.source === 'screen'
  const showAudio = call.phase === 'active' || call.phase === 'reconnecting'
  const sending = !!call.camera && call.camera !== 'off'
  const invite = call.phase === 'incoming' && call.requestedVideo
  return <>
    {invite && <Handset compact={compact} video accept onPress={() => actions.answer(true)} label="Ответить с видео" />}
    {call.phase === 'incoming' && <Handset compact={compact} accept onPress={() => actions.answer(false)}
      label={invite ? 'Ответить голосом' : 'Принять'} />}
    {call.audioFallback && actions.audioOnly &&
      <Handset compact={compact} accept onPress={actions.audioOnly} label="Позвонить голосом" />}
    {expand && <IconButton icon={Maximize2} symbol="arrow.up.left.and.arrow.down.right" label="Развернуть" onPress={expand} />}
    {showAudio && <>
      {actions.play && call.playbackBlocked &&
        <IconButton icon={Volume2} label="Включить звук" onPress={actions.play} />}
      {actions.speaker && <IconButton icon={Volume2} symbol="speaker.wave.2.fill" selected={call.speaker}
        label="Громкая связь" onPress={actions.speaker} />}
      <IconButton icon={call.muted ? MicOff : Mic} symbol={call.muted ? 'mic.slash.fill' : 'mic.fill'}
        label={call.muted ? 'Включить микрофон' : 'Выключить микрофон'} selected={call.muted} onPress={actions.mute} />
    </>}
    {(sending || (call.videoEnabled && showAudio)) &&
      <IconButton icon={screen ? MonitorOff : sending ? Video : VideoOff}
        symbol={screen ? 'stop.fill' : sending ? 'video.fill' : 'video.slash.fill'}
        label={screen ? 'Остановить показ' : sending ? 'Выключить камеру' : 'Включить камеру'} selected={sending}
        disabled={!sending && call.phase !== 'active'} onPress={() => actions.camera(!sending)} />}
    {!screen && !expand && sending && call.camera !== 'paused' && <IconButton icon={SwitchCamera} symbol="camera.rotate.fill"
      label="Сменить камеру" onPress={actions.flip} />}
    {showAudio && more && <IconButton icon={Ellipsis} symbol="ellipsis" label="Ещё" onPress={more} />}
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
  if (call.source === 'screen') return call.camera === 'on' ? 'Вы показываете экран' :
    call.screenReady ? 'Собеседник согласился' : call.camera === 'paused' ? 'Показ на паузе' : 'Запрос показа экрана…'
  if (call.remoteSource === 'screen' && call.remoteCamera === 'on') return 'Экран собеседника'
  if (call.remoteSource === 'screen' && call.remoteCamera === 'off') return 'Собеседник выбирает экран…'
  if (call.camera === 'requested') return 'Ожидаем согласия на видео…'
  if (call.remoteCamera === 'paused') return 'Видео собеседника на паузе'
  if (call.muted) return 'Микрофон выключен'
  return phases.active
}

function Notices({ call, actions }: { call: CallStatus; actions: Calls }) {
  const { colors } = useTheme()
  const screen = call.remoteSource === 'screen'
  const request = call.remoteRequest
  if (call.remoteCamera === 'requested' && request) return <View key={request} style={styles.notice}>
    <AppText accessibilityRole="alert" variant="callout" style={{ textAlign: 'center' }}>
      {screen ? 'Собеседник хочет показать экран.' : 'Собеседник предлагает видео. Ваша камера останется выключенной.'}
    </AppText>
    <View style={styles.choices}>
      <Pressable accessibilityRole="button" onPress={() => actions.receive(true, request)}
        style={[styles.choice, { backgroundColor: colors.accent }]}>
        <AppText variant="callout" tone="onAccent">{screen ? 'Смотреть экран' : 'Показать видео'}</AppText>
      </Pressable>
      <Pressable accessibilityRole="button" onPress={() => actions.receive(false, request)} style={styles.choice}>
        <AppText variant="callout">{screen ? 'Отказаться' : 'Остаться на аудио'}</AppText>
      </Pressable>
    </View>
  </View>
  return <>
    {call.screenReady && call.screenRequest && <Pressable key={call.screenRequest}
      accessibilityRole="button" onPress={() => actions.share(call.screenRequest)}
      style={[styles.choice, { alignSelf: 'center', backgroundColor: colors.accent }]}>
      <AppText variant="headline" tone="onAccent">Выбрать экран</AppText>
    </Pressable>}
    {screen && request &&
      <Pressable key={request} accessibilityRole="button" onPress={() => actions.receive(false, request)}
        style={[styles.choice, { alignSelf: 'center' }]}>
        <AppText variant="callout" tone="accent">Прекратить просмотр</AppText>
      </Pressable>}
    {call.videoNotice && <StatusText variant="callout" style={styles.message}>{call.videoNotice}</StatusText>}
  </>
}

// A persistent row leaves the composer and navigation usable. A browser
// dialog makes the rest of the DOM inert, so expose the same actions inside.
export function CallBar({ inside = false }: { inside?: boolean }) {
  const controller = useContext(Context)
  const invitations = useContext(Invitations)
  const { colors } = useTheme()
  const { top, left, right } = useSafeAreaInsets()
  const { width, fontScale } = useWindowDimensions()
  const { chats, show } = useChats()
  const [menu, setMenu] = useState(false)
  const [corner, setCorner] = useState(1)
  const [webPip, setWebPip] = useState(false)
  const bounds = useMiniBounds()
  const callId = controller?.call?.callId
  const presented = controller?.call?.phase === 'incoming' && controller.actions.presented
  useEffect(() => {
    if (!callId || !presented) return
    // A socket event (or even a completed /current) isn't proof that the
    // user could see the invitation. Wait for the mounted bar to be visible.
    const visible = () => {
      if (document.visibilityState === 'visible' && document.hasFocus()) presented(callId)
    }
    visible()
    window.addEventListener('focus', visible)
    document.addEventListener('visibilitychange', visible)
    return () => {
      window.removeEventListener('focus', visible)
      document.removeEventListener('visibilitychange', visible)
    }
  }, [callId, presented])
  useLayoutEffect(() => { setMenu(false); setCorner(1); setWebPip(false) }, [callId])
  useLayoutEffect(() => {
    if (controller?.call?.remoteCamera === 'requested') setMenu(false)
  }, [controller?.call?.remoteCamera])
  if (!controller?.call) {
    const message = invitations?.notice?.message ?? controller?.notice
    if (!message) return null
    const retry = invitations?.notice?.retry
    const dismiss = invitations?.notice ? invitations.clicks.dismiss : controller!.dismiss
    return <View style={[styles.bar, { paddingTop: inside ? 0 : top, borderColor: colors.divider,
      backgroundColor: colors.surface, paddingLeft: left, paddingRight: right }]}>
      <View testID="call-bar" style={styles.row}>
        <StatusText variant="callout" style={{ flex: 1 }}>{message}</StatusText>
        {retry && <Pressable accessibilityRole="button" onPress={retry} style={styles.choice}>
          <AppText variant="callout" tone="accent">Повторить</AppText>
        </Pressable>}
        <IconButton label="Скрыть уведомление о звонке" icon={X} symbol="xmark" onPress={dismiss} />
      </View>
    </View>
  }
  const { call, actions } = controller
  const chat = chats.find(row => row.chat_id === call.chatId)
  const invite = call.phase === 'incoming' && call.requestedVideo
  const compact = inside || width / fontScale < (invite ? 840 : 750)
  const title = chat?.title || call.title || 'SimpleChat'
  const caption = status(call)
  const timer = call.connectedAt != null && <Elapsed started={call.connectedAt} />
  const notices = <Notices call={call} actions={actions} />
  const pip = webPip || !!call.pipActive
  const video = !!(call.localStream || (call.camera && call.camera !== 'off') ||
    call.remoteCamera === 'on' || call.remoteCamera === 'paused')
  const { protectedView, mini, minimize } = controller
  const expand = () => {
    if (webPip && document.pictureInPictureElement) void document.exitPictureInPicture().catch(() => {})
    if (call.pipActive) actions.pip?.(false)
    if (inside) show(null)
    minimize(false)
  }
  const options = menu && <CallMenu call={protectedView ? { ...call, canShare: false } : call}
    actions={actions} close={() => setMenu(false)} />
  const more = () => setMenu(true)
  const stage = video && !inside && !mini && <DarkSurface>
    <VideoStage call={call} chat={chat} title={title} notices={notices} actions={actions}
      minimize={() => minimize(true)} webPip={webPip} setWebPip={setWebPip}
      status={<><AppText variant="caption" tone="secondary" numberOfLines={2} style={{ flexShrink: 1 }}
        accessibilityLiveRegion="polite">{caption}</AppText>{timer}</>}
      controls={<Controls call={call} compact actions={actions} more={more} />} />
  </DarkSurface>
  const floating = video && !inside && mini && !pip && !call.screenReady &&
    call.remoteCamera !== 'requested' && bounds.width >= 210 && bounds.height >= 170 && !call.playbackBlocked
  // Keep the dialog's video element alive while the browser owns PiP.
  return <>
    {stage}
    {floating && <DarkSurface><Mini call={call} actions={actions} title={title} chat={chat}
      bounds={bounds} expand={expand} corner={corner} setCorner={setCorner} /></DarkSurface>}
    {(!video || inside || pip || (!floating && mini)) &&
    <View style={[styles.bar, { paddingTop: inside ? 0 : top, borderColor: colors.divider,
      backgroundColor: colors.surface, paddingLeft: left, paddingRight: right }]}>
      <View testID="call-bar" style={[styles.row, invite && !compact && { maxWidth: 840 }]}>
        {!inside && width >= 470 && <Avatar name={title} size={38} chat={chat} />}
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
        <Controls call={call} compact={compact} actions={actions} more={more} expand={video ? expand : undefined} />
      </View>
      {notices}
    </View>}
    {options}
  </>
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
  if (!controller) return null
  const preferences = controller.videoCalls && !controller.call && <VideoPreferences actions={controller.actions} />
  if (!controller.device || !controller.actions.configure) return preferences ? <Section>
    <Label>Видеозвонки</Label>{preferences}
  </Section> : null
  const { device, call, actions } = controller
  const enabled = device === 'enabled' || device === 'foreground'
  return <Section>
    <View style={{ gap: space.sm, padding: space.md }}>
      <Label>{controller.videoCalls ? 'Звонки' : 'Аудиозвонки'}</Label>
      <Note>{descriptions[device]}</Note>
      {device === 'blocked' && unavailable &&
        <Note>Откройте настройки iOS, выберите SimpleChat и включите микрофон.</Note>}
    </View>
    {preferences}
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
  row: { ...layout.row, gap: space.xs, flexWrap: 'wrap', padding: space.sm, alignSelf: 'center', width: '100%', maxWidth: 680 },
  notice: { alignItems: 'center', padding: space.sm, gap: space.sm },
  choices: { flexDirection: 'row', flexWrap: 'wrap', justifyContent: 'center', gap: space.xs },
  choice: { minHeight: 44, paddingHorizontal: space.sm, justifyContent: 'center', borderRadius: 22 },
  message: { textAlign: 'center', paddingHorizontal: space.md, paddingBottom: space.sm },
})
