import { requireNativeView } from 'expo'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type PropsWithChildren, type ReactNode } from 'react'
import { AppState, Keyboard, PanResponder, Platform, Pressable, StyleSheet, View, type ViewProps } from 'react-native'
import { useSafeAreaInsets } from 'react-native-safe-area-context'
import type { Chat } from '../../api/chat'
import { voice } from '../../platform/voice'
import { Avatar } from '../../ui/Avatar'
import { AppText } from '../../ui/controls'
import { radius, space } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import type { CallStatus } from './model'

const web = Platform.OS === 'web'
const NativeVideo = !web && voice && requireNativeView<ViewProps & { callId: string; local: boolean }>('SimpleChatCalls')

// The call controller owns both tracks. Destroying a renderer only detaches
// its view. In particular, remote audio never goes through a video element.
function Picture({ call, local }: { call: CallStatus; local: boolean }) {
  const ref = useRef<HTMLVideoElement>(null)
  const stream = local ? call.localStream : call.remoteStream
  useLayoutEffect(() => {
    const player = ref.current
    if (!player || !stream) return
    player.muted = true
    player.srcObject = stream
    void player.play().catch(() => {})
    return () => { player.srcObject = null }
  }, [stream])
  if (web) return <video ref={ref} autoPlay muted playsInline aria-hidden disablePictureInPicture
    data-testid={local ? 'call-preview' : 'call-remote'}
    style={{ width: '100%', height: '100%', objectFit: local ? 'cover' : 'contain',
      transform: local && call.front !== false ? 'scaleX(-1)' : undefined }} />
  return NativeVideo && call.callId ? <NativeVideo pointerEvents="none" aria-hidden
    callId={call.callId} local={local} style={StyleSheet.absoluteFill} /> : null
}

// Keep the preview in the free rectangle between the header and the controls.
// Store the chosen corner separately from the transient drag offset, so it
// survives rotation and split-view resizing without storing screen coordinates.
function Preview({ call, width, height }: { call: CallStatus; width: number; height: number }) {
  const { colors } = useTheme()
  const [corner, setCorner] = useState(1)
  const [offset, move] = useState({ dx: 0, dy: 0 })
  const margin = space.md
  const w = Math.round(Math.min(192, width * .32, height * .32))
  const h = Math.round(w * 4 / 3)
  const x = Math.max(0, width - w - margin * 2)
  const y = Math.max(0, height - h - margin * 2)
  const originX = corner === 1 || corner === 2 ? x : 0
  const originY = corner >= 2 ? y : 0
  const snap = useCallback((dx: number, dy: number) => {
    const right = originX + dx > x / 2
    setCorner(originY + dy > y / 2 ? (right ? 2 : 3) : (right ? 1 : 0))
    move({ dx: 0, dy: 0 })
  }, [originX, originY, x, y])
  const drag = useMemo(() => PanResponder.create({
    onMoveShouldSetPanResponderCapture: (_, g) => Math.abs(g.dx) + Math.abs(g.dy) > 5,
    onPanResponderMove: (_, { dx, dy }) => move({ dx, dy }),
    onPanResponderRelease: (_, { dx, dy }) => snap(dx, dy),
    onPanResponderTerminate: () => move({ dx: 0, dy: 0 }),
  }), [snap])
  const pointer = useRef<{ id: number; x: number; y: number; moved: boolean } | null>(null)
  if (!w) return null
  const next = () => setCorner(current => (current + 1) % 4)
  const label = 'Переместить своё видео'
  const frame = {
    width: w, height: h, borderRadius: radius.button, backgroundColor: colors.surface,
    borderWidth: 1, borderColor: colors.outline,
    left: margin + Math.min(x, Math.max(0, originX + offset.dx)),
    top: margin + Math.min(y, Math.max(0, originY + offset.dy)),
  }
  // Pointer capture keeps mouse and touch drags active outside the small
  // preview. The click following a drag must not advance a second corner.
  if (web) return <button type="button" aria-label={label}
    style={{ ...frame, position: 'absolute', padding: 0, overflow: 'hidden', touchAction: 'none',
      userSelect: 'none', cursor: 'grab', borderStyle: 'solid', boxSizing: 'border-box' }}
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
    <Picture call={call} local />
  </button>
  return <View {...drag.panHandlers} style={[frame, { position: 'absolute', overflow: 'hidden' }]}>
    <Pressable accessibilityRole="button" accessibilityLabel={label}
      accessibilityHint="Переносит превью в следующий угол"
      onPress={next} style={{ flex: 1 }}>
      <View pointerEvents="none" style={StyleSheet.absoluteFill}><Picture call={call} local /></View>
    </Pressable>
  </View>
}

function Layer({ title, children }: PropsWithChildren<{ title: string }>) {
  const ref = useRef<HTMLDialogElement>(null)
  const [active, setActive] = useState(AppState.currentState === 'active')
  useLayoutEffect(() => {
    const dialog = ref.current
    if (!dialog) return
    dialog.showModal()
    return () => dialog.close()
  }, [])
  useEffect(() => {
    if (web) return
    Keyboard.dismiss()
    const subscription = AppState.addEventListener('change', state => setActive(state === 'active'))
    return () => subscription.remove()
  }, [])
  if (web) return <dialog ref={ref} aria-label={'Видеозвонок, ' + title} onCancel={event => event.preventDefault()}
    style={{ width: '100%', height: '100%', maxWidth: 'none', maxHeight: 'none', margin: 0,
      padding: 0, border: 0, background: 'black', overflow: 'hidden' }}>
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>{children}</div>
  </dialog>
  // Stay inside SessionGate's privacy cover. Do not present another native
  // modal when CallKit or the permissions dialog already owns the screen.
  return active ? <View accessibilityViewIsModal style={[StyleSheet.absoluteFill, { zIndex: 100 }]}>{children}</View> : null
}

type StageProps = {
  title: string
  chat?: Chat
  call: CallStatus
  status: ReactNode
  controls: ReactNode
  notices: ReactNode
}

export function VideoStage({ title, chat, call, status, controls, notices }: StageProps) {
  const { colors } = useTheme()
  const { top, bottom, left, right } = useSafeAreaInsets()
  const [size, setSize] = useState({ width: 0, height: 0 })
  const local = web ? !!call.localStream : !!call.camera && call.camera !== 'off'
  const remote = call.remoteCamera === 'on' && (!web || !!call.remoteStream)
  return <Layer title={title}>
    <View testID="video-call" style={{ flex: 1, backgroundColor: colors.canvas,
      paddingTop: top, paddingBottom: bottom, paddingLeft: left, paddingRight: right }}>
      <View style={styles.heading}>
        <AppText variant="headline" numberOfLines={1} style={{ flexShrink: 1 }}>{title}</AppText>
        {status}
      </View>
      <View style={styles.stage} onLayout={({ nativeEvent: { layout } }) =>
        setSize({ width: layout.width, height: layout.height })}>
        {remote ? <View style={StyleSheet.absoluteFill}><Picture call={call} local={false} /></View> :
          <Avatar name={title} chat={chat} size={Math.min(116, Math.max(48, size.height * .25))} />}
        {local && <Preview call={call} {...size} />}
      </View>
      {notices}
      <View style={[styles.controls, { backgroundColor: colors.surface }]}>{controls}</View>
    </View>
  </Layer>
}

const styles = StyleSheet.create({
  heading: { flexDirection: 'row', alignItems: 'center', justifyContent: 'center', padding: space.md,
    minHeight: 52, gap: space.md },
  stage: { flex: 1, justifyContent: 'center', alignItems: 'center', overflow: 'hidden' },
  controls: { flexDirection: 'row', alignSelf: 'center', alignItems: 'center', justifyContent: 'center',
    flexWrap: 'wrap', borderRadius: radius.floating, padding: space.sm, margin: space.sm, gap: space.sm },
})
