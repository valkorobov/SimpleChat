import { ArrowUp, Lock, Mic, Square, Trash2 } from 'lucide-react-native'
import { useEffect, useRef } from 'react'
import { Animated, Platform, View } from 'react-native'
import { AppText, IconButton } from '../../ui/controls'
import { layout } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { useTheme } from '../../ui/theme'
import { clock, limitSeconds, movement } from './model'
import type { Recorder } from './useVoiceRecorder'
import { VoicePlayer } from './VoicePlayer'

export const recordLabel = 'Записать голосовое сообщение'

export function VoicePanel({ voice, compact }: { voice: Recorder; compact: boolean }) {
  const { colors } = useTheme()
  const { time, level } = voice.meter
  const locked = voice.phase === 'locked'
  const countdown = time >= limitSeconds - 10
  const holding = voice.phase === 'holding'
  return <View style={{ position: 'absolute', top: 4, bottom: 4, left: 5, right: 56,
    flexDirection: 'row', alignItems: 'center', gap: compact ? 3 : 8, backgroundColor: colors.surface, borderRadius: 22 }}>
    {locked || voice.clip ? <IconButton icon={Trash2} symbol="trash" danger label="Удалить запись" onPress={voice.cancel} />
      : holding && voice.offset.x < -32 ? <Trash2 size={20} color={colors.danger} />
      : <View style={{ height: 10, width: 10, marginLeft: 10, backgroundColor: colors.danger, borderRadius: 5 }} />}
    {voice.clip ? <View style={{ flex: 1, minWidth: 0 }}>
      <VoicePlayer source={{ uri: voice.clip.file.uri }} duration={voice.clip.duration} waveform={voice.clip.waveform} />
    </View> : locked || holding ? <>
      <AppText variant="callout" tone={countdown ? 'danger' : 'text'} style={{ fontVariant: ['tabular-nums'] }}>
        {countdown ? '−' + clock(Math.ceil(limitSeconds - time)) : clock(time)}
      </AppText>
      <View aria-hidden style={{ flexDirection: 'row', gap: 2, alignItems: 'center' }}>
        {[.45, .8, 1, .6, .35].map((scale, i) => <View key={i} style={{ width: 2, borderRadius: 2,
          backgroundColor: colors.accent, height: 4 + 24 * scale * Math.min(1, level * 3) }} />)}
      </View>
      {locked ? <View style={{ flex: 1, alignItems: 'flex-end' }}>
        <IconButton icon={Square} symbol="stop.fill" label="Остановить запись" onPress={voice.stop} />
      </View> : <AppText tone={voice.offset.x < -32 ? 'danger' : 'secondary'} numberOfLines={1} variant="caption"
        style={{ flex: 1, textAlign: 'center', transform: [{ translateX: voice.offset.x / 5 }] }}>
        {compact ? '← Отмена' : Platform.OS === 'web' ? '← Отменить    ↑ Закрепить' : '← Проведите для отмены'}
      </AppText>}
    </> : <AppText variant="callout" numberOfLines={1} style={{ flex: 1 }}>
      {voice.phase === 'waiting' ? 'Включаем микрофон…' : 'Завершаем запись…'}
    </AppText>}
  </View>
}

export function VoiceButton({ voice, empty, submit, disabled }: {
  voice: Recorder; empty: boolean; submit(): void; disabled: boolean
}) {
  const { colors, reduceMotion } = useTheme()
  const holding = voice.phase === 'holding'
  const mic = holding || voice.phase === 'waiting' || (!voice.busy && empty)
  const scale = useRef(new Animated.Value(1)).current
  useEffect(() => {
    Animated.timing(scale, { toValue: holding && !reduceMotion ? 1.18 : 1, duration: 130,
      useNativeDriver: Platform.OS !== 'web' }).start()
  }, [holding, reduceMotion, scale])
  const label = mic ? recordLabel : voice.busy ? 'Отправить голосовое сообщение' : 'Отправить'
  const hint = 'Удерживайте для записи. Влево — отменить, вверх — закрепить.'
  function tap(accessible = false) {
    if (voice.busy) return
    if (empty) return accessible ? voice.start() : voice.hint()
    if (!disabled) submit()
  }
  const icon = <Animated.View pointerEvents="none" style={[layout.icon, { backgroundColor: holding ? colors.danger : colors.accent,
    transform: [{ scale }] }]}>
    <SymbolIcon icon={mic ? Mic : ArrowUp} symbol={mic ? 'mic.fill' : 'arrow.up'} size={22} bold color={colors.onAccent} />
  </Animated.View>
  const sendPress = useRef<{ x: number; y: number } | null>(null)
  function press(x: number, y: number) {
    sendPress.current = ready ? { x, y } : null
    if (!ready) voice.down(x, y)
  }
  function release(x: number, y: number) {
    const start = sendPress.current
    sendPress.current = null
    if (!start) voice.up(x, y, tap)
    else if (ready && movement(x - start.x, y - start.y) === 'send') voice.send()
  }
  const ready = voice.phase === 'locked' || voice.phase === 'preview'
  const pointer = useRef<number | null>(null)
  function lost() { sendPress.current = null; pointer.current = null; voice.lost() }

  // Never replace the event target while a finger is moving outside the button.
  return <View style={{ zIndex: 2 }}>
    {holding && <View pointerEvents="none" style={{ position: 'absolute', bottom: 56, borderRadius: 22, width: 44,
      height: 78 + voice.offset.y * .45, justifyContent: 'center', alignItems: 'center',
      backgroundColor: colors.surface, borderWidth: 1, borderColor: colors.outline }}>
      <Lock size={19} color={colors.accent} />
      {voice.offset.y > -36 && <ArrowUp size={16} color={colors.secondary} />}
    </View>}
    {Platform.OS === 'web' ?
      <button type="button" aria-label={label} title={hint} data-sc="primary"
        style={{ display: 'flex', border: 0, background: 'transparent', borderRadius: '50%', padding: 0, cursor: 'pointer',
          touchAction: 'none', userSelect: 'none', WebkitTouchCallout: 'none' }}
        onContextMenu={e => e.preventDefault()}
        onPointerDown={e => {
          if (!e.isPrimary || pointer.current !== null) return lost()
          if (e.button !== 0) return
          e.preventDefault()
          pointer.current = e.pointerId
          e.currentTarget.setPointerCapture(e.pointerId)
          press(e.clientX, e.clientY)
        }}
        onPointerMove={e => { if (pointer.current === e.pointerId) voice.move(e.clientX, e.clientY) }}
        onPointerCancel={lost}
        onLostPointerCapture={e => { if (pointer.current === e.pointerId) lost() }}
        onPointerUp={e => {
          if (pointer.current !== e.pointerId) return
          pointer.current = null
          release(e.clientX, e.clientY)
        }}
        onClick={e => { if (e.detail === 0) ready ? voice.send() : tap(true) }}>{icon}</button> :
      <View accessible accessibilityRole="button" accessibilityLabel={label} accessibilityHint={hint}
        accessibilityActions={[{ name: 'activate' }, { name: 'record', label: recordLabel }]}
        onAccessibilityAction={e => e.nativeEvent.actionName === 'record' ? voice.start() : ready ? voice.send() : tap(true)}
        onStartShouldSetResponder={() => true}
        onResponderGrant={e => press(e.nativeEvent.pageX, e.nativeEvent.pageY)}
        onResponderMove={e => e.nativeEvent.touches.length > 1 ? lost() : voice.move(e.nativeEvent.pageX, e.nativeEvent.pageY)}
        onResponderRelease={e => release(e.nativeEvent.pageX, e.nativeEvent.pageY)}
        onResponderTerminationRequest={() => false} onResponderTerminate={lost}>{icon}</View>}
  </View>
}
