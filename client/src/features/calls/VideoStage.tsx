import { requireNativeView } from 'expo'
import { Maximize2, Mic, MicOff, Minimize2, MonitorOff, PhoneOff, PictureInPicture2, Video, VideoOff } from 'lucide-react-native'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type PropsWithChildren, type ReactNode } from 'react'
import { AppState, Keyboard, PanResponder, Platform, Pressable, StyleSheet, useWindowDimensions, View, type ViewProps } from 'react-native'
import { useSafeAreaInsets } from 'react-native-safe-area-context'
import type { Chat } from '../../api/chat'
import { voice } from '../../platform/voice'
import { Avatar } from '../../ui/Avatar'
import { AppText, IconButton } from '../../ui/controls'
import { radius, space } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import type { Calls, CallStatus } from './model'
import { features } from './features'

const web = Platform.OS === 'web'
const NativeVideo = !web && voice && requireNativeView<ViewProps & { callId: string; local: boolean }>('SimpleChatCalls')

// The call controller owns both tracks. Destroying a renderer only detaches
// its view. In particular, remote audio never goes through a video element.
function Picture({ call, local, player }: {
  call: CallStatus; local: boolean; player?: React.RefObject<HTMLVideoElement | null>
}) {
  const internal = useRef<HTMLVideoElement>(null)
  const ref = player ?? internal
  const stream = local ? call.localStream : call.remoteStream
  useLayoutEffect(() => {
    const player = ref.current
    if (!player || !stream) return
    player.muted = true
    player.srcObject = stream
    void player.play().catch(() => {})
    return () => {
      if (document.pictureInPictureElement === player) void document.exitPictureInPicture().catch(() => {})
      player.srcObject = null
    }
  }, [stream, ref])
  if (web) return <video ref={ref} autoPlay muted playsInline aria-hidden
    disablePictureInPicture={local || call.remoteSource === 'screen' || !player}
    data-testid={local ? 'call-preview' : 'call-remote'}
    style={{ width: '100%', height: '100%', objectFit: local && call.source !== 'screen' ? 'cover' : 'contain',
      transform: local && call.source !== 'screen' && call.front !== false ? 'scaleX(-1)' : undefined }} />
  return NativeVideo && call.callId ? <NativeVideo pointerEvents="none" aria-hidden
    callId={call.callId} local={local} style={StyleSheet.absoluteFill} /> : null
}

// Keep the preview in the free rectangle between the header and the controls.
// Store the chosen corner separately from the transient drag offset, so it
// survives rotation and split-view resizing without storing screen coordinates.
function Floating({ width, height, w, h, label, children, controls, corner, setCorner }: PropsWithChildren<{
  width: number; height: number; w: number; h: number; label: string; controls?: ReactNode
  corner: number; setCorner: (value: number) => void
}>) {
  const { colors } = useTheme()
  const [offset, move] = useState({ dx: 0, dy: 0 })
  const margin = space.md
  const x = Math.max(0, width - w - margin * 2)
  const y = Math.max(0, height - h - margin * 2)
  const originX = corner === 1 || corner === 2 ? x : 0
  const originY = corner >= 2 ? y : 0
  const snap = useCallback((dx: number, dy: number) => {
    const right = originX + dx > x / 2
    setCorner(originY + dy > y / 2 ? (right ? 2 : 3) : (right ? 1 : 0))
    move({ dx: 0, dy: 0 })
  }, [originX, originY, x, y, setCorner])
  const drag = useMemo(() => PanResponder.create({
    onMoveShouldSetPanResponderCapture: (_, g) => Math.abs(g.dx) + Math.abs(g.dy) > 5,
    onPanResponderMove: (_, { dx, dy }) => move({ dx, dy }),
    onPanResponderRelease: (_, { dx, dy }) => snap(dx, dy),
    onPanResponderTerminate: () => move({ dx: 0, dy: 0 }),
  }), [snap])
  const pointer = useRef<{ id: number; x: number; y: number; moved: boolean } | null>(null)
  if (!w) return null
  const next = () => setCorner((corner + 1) % 4)
  const frame = {
    width: w, height: h, borderRadius: radius.button, backgroundColor: colors.surface,
    borderWidth: 1, borderColor: colors.outline,
    left: margin + Math.min(x, Math.max(0, originX + offset.dx)),
    top: margin + Math.min(y, Math.max(0, originY + offset.dy)),
  }
  // Pointer capture keeps mouse and touch drags active outside the small
  // preview. The click following a drag must not advance a second corner.
  return <View style={[frame, { position: 'absolute', overflow: 'hidden' }]} testID={controls ? 'call-mini' : undefined}>
    {web ? <button type="button" aria-label={label}
    style={{ width: '100%', flex: 1, minHeight: 0, padding: 0, overflow: 'hidden', touchAction: 'none',
      userSelect: 'none', cursor: 'grab', border: 0, background: 'transparent', position: 'relative' }}
    onPointerDown={event => {
      if (!event.isPrimary || event.button !== 0) return
      pointer.current = { id: event.pointerId, x: event.clientX, y: event.clientY, moved: false }
      event.currentTarget.setPointerCapture(event.pointerId)
    }}
    onPointerMove={event => {
      const start = pointer.current
      if (start?.id !== event.pointerId || !event.currentTarget.hasPointerCapture(event.pointerId)) return
      const dx = event.clientX - start.x
      const dy = event.clientY - start.y
      if (Math.abs(dx) + Math.abs(dy) > 5) start.moved = true
      if (start.moved) move({ dx, dy })
    }}
    onPointerUp={event => {
      const start = pointer.current
      if (start?.id === event.pointerId && start.moved) snap(event.clientX - start.x, event.clientY - start.y)
    }}
    onPointerCancel={() => { pointer.current = null; move({ dx: 0, dy: 0 }) }}
    onClick={event => { if (!event.detail || !pointer.current?.moved) next() }}>
    {children}
  </button> : <View {...drag.panHandlers} style={{ flex: 1 }}>
    <Pressable accessibilityRole="button" accessibilityLabel={label}
      accessibilityHint="Переносит видео в следующий угол"
      onPress={next} style={{ flex: 1 }}>
      <View pointerEvents="none" style={[StyleSheet.absoluteFill, styles.center]}>{children}</View>
    </Pressable>
    </View>}
    {controls}
  </View>
}

export function Layer({ title, children, cancel, hidden }: PropsWithChildren<{
  title: string; cancel?: () => void; hidden?: boolean
}>) {
  const ref = useRef<HTMLDialogElement>(null)
  const [active, setActive] = useState(AppState.currentState === 'active')
  useLayoutEffect(() => {
    const dialog = ref.current
    if (!dialog || hidden) return
    dialog.showModal()
    return () => dialog.close()
  }, [hidden])
  useEffect(() => {
    if (web) return
    Keyboard.dismiss()
    const subscription = AppState.addEventListener('change', state => setActive(state === 'active'))
    return () => subscription.remove()
  }, [])
  if (web) return <dialog ref={ref} aria-label={title}
    onKeyDown={event => {
      if (event.key !== 'Escape') return
      event.stopPropagation()
      event.preventDefault()
      if (!event.repeat && !event.nativeEvent.isComposing) cancel?.()
    }}
    onCancel={event => { event.stopPropagation(); event.preventDefault(); cancel?.() }}
    style={{ width: '100%', height: '100%', maxWidth: 'none', maxHeight: 'none', margin: 0,
      padding: 0, border: 0, background: 'transparent', overflow: 'hidden' }}>
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>{children}</div>
  </dialog>
  // Stay inside SessionGate's privacy cover. Do not present another native
  // modal when CallKit or the permissions dialog already owns the screen.
  return active && !hidden ? <View accessibilityViewIsModal style={[StyleSheet.absoluteFill, { zIndex: 100 }]}>{children}</View> : null
}

type StageProps = {
  title: string
  chat?: Chat
  call: CallStatus
  status: ReactNode
  controls: ReactNode
  notices: ReactNode
  minimize: () => void
  actions: Calls
  webPip: boolean
  setWebPip: (active: boolean) => void
}

export function VideoStage({ title, chat, call, status, controls, notices, minimize, actions, webPip, setWebPip }: StageProps) {
  const player = useRef<HTMLVideoElement>(null)
  const [corner, setCorner] = useState(1)
  const [error, setError] = useState(false)
  const { colors } = useTheme()
  const { top, bottom, left, right } = useSafeAreaInsets()
  const [size, setSize] = useState({ width: 0, height: 0 })
  const local = call.source !== 'screen' && (web ? !!call.localStream : !!call.camera && call.camera !== 'off')
  const remote = call.remoteCamera === 'on' && (!web || !!call.remoteStream)
  const width = Math.round(Math.min(192, size.width * .32, size.height * .32))
  const viewingScreen = call.remoteSource === 'screen' && remote
  const canPip = features.pip && remote && call.remoteSource !== 'screen' && call.source !== 'screen' &&
    (web ? typeof document !== 'undefined' && document.pictureInPictureEnabled &&
      typeof HTMLVideoElement.prototype.requestPictureInPicture === 'function' : call.canPip)
  useLayoutEffect(() => {
    const video = player.current
    if (!video || !canPip) { if (web) setWebPip(false); return }
    const enter = () => setWebPip(true)
    const exit = () => setWebPip(false)
    video.addEventListener('enterpictureinpicture', enter)
    video.addEventListener('leavepictureinpicture', exit)
    return () => {
      video.removeEventListener('enterpictureinpicture', enter)
      video.removeEventListener('leavepictureinpicture', exit)
      if (document.pictureInPictureElement === video) void document.exitPictureInPicture().catch(() => {})
      setWebPip(false)
    }
  }, [canPip, setWebPip, call.remoteStream])
  function pip() {
    if (!web) return actions.pip?.(true)
    setError(false)
    void player.current?.requestPictureInPicture().catch(() => setError(true))
  }
  return <Layer title={'Видеозвонок, ' + title} hidden={webPip || call.pipActive}>
    <View testID="video-call" style={{ flex: 1, backgroundColor: colors.canvas,
      paddingTop: top, paddingBottom: bottom, paddingLeft: left, paddingRight: right }}>
      <View style={styles.heading}>
        {features.mini && <IconButton label="Свернуть" icon={Minimize2}
          symbol="arrow.down.right.and.arrow.up.left" onPress={minimize} />}
        <AppText variant="headline" numberOfLines={1} style={{ flexShrink: 1 }}>{title}</AppText>
        {status}
        {local && viewingScreen && <View style={styles.thumbnail}><Picture call={call} local /></View>}
        {canPip && <IconButton label="Картинка в картинке" icon={PictureInPicture2} symbol="pip.enter" onPress={pip} />}
      </View>
      <View style={styles.stage} onLayout={({ nativeEvent: { layout } }) =>
        setSize({ width: layout.width, height: layout.height })}>
        {remote ? <View style={StyleSheet.absoluteFill}><Picture call={call} local={false} player={player} /></View> :
          <Avatar name={title} chat={chat} size={Math.min(116, Math.max(48, size.height * .25))} />}
        {local && !viewingScreen && <Floating {...size} w={width} h={Math.round(width * 4 / 3)} label="Переместить своё видео"
          corner={corner} setCorner={setCorner}><Picture call={call} local /></Floating>}
      </View>
      {error && <AppText accessibilityRole="alert" variant="caption" style={{ textAlign: 'center' }}>Браузер не открыл отдельное окно.</AppText>}
      {notices}
      <View style={[styles.controls, { backgroundColor: colors.surface }]}>{controls}</View>
    </View>
  </Layer>
}

export function useMiniBounds() {
  const { top, bottom, left, right } = useSafeAreaInsets()
  const { width, height } = useWindowDimensions()
  const [keyboard, setKeyboard] = useState(0)
  useEffect(() => {
    if (web) {
      const viewport = window.visualViewport
      if (!viewport) return
      const adjust = () => setKeyboard(Math.max(0, height - viewport.height - viewport.offsetTop))
      adjust()
      viewport.addEventListener('resize', adjust)
      viewport.addEventListener('scroll', adjust)
      return () => {
        viewport.removeEventListener('resize', adjust)
        viewport.removeEventListener('scroll', adjust)
      }
    }
    const move = Keyboard.addListener('keyboardWillChangeFrame', event =>
      setKeyboard(Math.max(0, height - event.endCoordinates.screenY)))
    const hide = Keyboard.addListener('keyboardWillHide', () => setKeyboard(0))
    return () => { move.remove(); hide.remove() }
  }, [height])
  const available = height - top - Math.max(bottom, keyboard) - 74
  return { top, left, width: width - left - right, height: available }
}

export function Mini({ call, actions, title, chat, expand, bounds, corner, setCorner }: {
  call: CallStatus; actions: Calls; title: string; chat?: Chat; expand: () => void
  bounds: ReturnType<typeof useMiniBounds>; corner: number; setCorner: (value: number) => void
}) {
  const screen = call.source === 'screen'
  const [active, setActive] = useState(web || AppState.currentState === 'active')
  useEffect(() => {
    if (web) return
    const subscription = AppState.addEventListener('change', state => setActive(state === 'active'))
    return () => subscription.remove()
  }, [])
  const sending = !!call.camera && call.camera !== 'off'
  const remote = call.remoteCamera === 'on' && (!web || !!call.remoteStream)
  const { colors } = useTheme()
  if (!active) return null
  return <View pointerEvents="box-none" style={[bounds, { position: 'absolute', zIndex: 95 }]}>
    <Floating {...bounds} w={182} h={Math.min(244, bounds.height - space.xxl)} corner={corner} setCorner={setCorner}
      label="Переместить мини-окно" controls={<View style={styles.miniActions}>
        <IconButton label="Развернуть" icon={Maximize2} symbol="arrow.up.left.and.arrow.down.right" onPress={expand} />
        <IconButton label={call.muted ? 'Включить микрофон' : 'Выключить микрофон'} selected={call.muted}
          icon={call.muted ? MicOff : Mic} symbol={call.muted ? 'mic.slash.fill' : 'mic.fill'} onPress={actions.mute} />
        <IconButton label={screen ? 'Остановить показ' : sending ? 'Выключить камеру' : 'Включить камеру'}
          icon={screen ? MonitorOff : sending ? Video : VideoOff} selected={sending} disabled={!sending && call.phase !== 'active'}
          symbol={screen ? 'stop.fill' : sending ? 'video.fill' : 'video.slash.fill'} onPress={() => actions.camera(!sending)} />
        <IconButton label="Завершить звонок" icon={PhoneOff} symbol="phone.down.fill" danger onPress={actions.end} />
      </View>}>
      {remote ? <Picture call={call} local={false} /> :
        <View style={[StyleSheet.absoluteFill, styles.center]}><Avatar name={title} chat={chat} size={56} /></View>}
      {screen && <View style={[styles.badge, { backgroundColor: colors.danger }]}>
        <AppText variant="caption" tone="onDanger">Показ экрана</AppText>
      </View>}
    </Floating>
  </View>
}

const styles = StyleSheet.create({
  thumbnail: { width: 52, height: 40, borderRadius: space.sm, overflow: 'hidden' },
  center: { alignItems: 'center', justifyContent: 'center' },
  miniActions: { flexDirection: 'row', justifyContent: 'space-evenly' },
  badge: { position: 'absolute', top: space.sm, alignSelf: 'center', paddingHorizontal: space.sm, borderRadius: space.sm },
  heading: { flexDirection: 'row', alignItems: 'center', justifyContent: 'center', padding: space.sm,
    minHeight: 52, gap: space.sm },
  stage: { flex: 1, justifyContent: 'center', alignItems: 'center', overflow: 'hidden' },
  controls: { flexDirection: 'row', alignSelf: 'center', alignItems: 'center', justifyContent: 'center',
    flexWrap: 'wrap', borderRadius: radius.floating, padding: space.xs, margin: space.sm, gap: space.xs },
})
