import { Download, Pause, Play } from 'lucide-react-native'
import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { AppState, Platform, Pressable, View, type ViewProps } from 'react-native'
import { download } from '../../platform/files'
import { AppText, Spinner } from '../../ui/controls'
import { SymbolIcon } from '../../ui/platform'
import { useTheme } from '../../ui/theme'
import { useCallInProgress } from '../calls'
import { openAudio } from './audio'
import { claimPlayback, clock, isRecording, observeRecording, type Playback, type Source } from './model'

type Props = {
  source: Source; duration: number; waveform?: number[] | null; details?: string
  disabled?: boolean; onLongPress?: () => void
  menu?: Pick<ViewProps, 'accessibilityActions' | 'onAccessibilityAction'>
}

export function VoicePlayer({ source, duration, waveform, disabled, details, onLongPress, menu }: Props) {
  const { colors } = useTheme()
  const call = useCallInProgress()
  const recording = useSyncExternalStore(observeRecording, isRecording, isRecording)
  const blocked = call || recording || disabled
  const [state, set] = useState<'idle' | 'loading' | 'playing' | 'paused' | 'error'>('idle')
  const [position, setPosition] = useState(0)
  const current = useRef<{ controller: AbortController; release: () => void; player?: Playback } | null>(null)
  const width = useRef(1)
  const playing = state === 'playing'
  const failed = state === 'error'
  const remote = 'messageId' in source
  const key = remote ? source.sessionId + source.messageId : source.uri

  function close() {
    const entry = current.current
    current.current = null
    entry?.controller.abort()
    entry?.player?.close()
    entry?.release()
  }
  function stop() {
    close()
    set('idle')
    setPosition(0)
  }
  function fail() {
    close()
    set('error')
  }
  useEffect(() => {
    if (blocked) stop()
    const sub = AppState.addEventListener('change', status => { if (status !== 'active') stop() })
    return () => { close(); sub.remove() }
  }, [key, blocked])
  useEffect(() => {
    if (!playing) return
    const entry = current.current
    let cancelled = false
    const timer = setInterval(async () => {
      try {
        const sample = await entry?.player?.status()
        if (!sample || cancelled || current.current !== entry) return
        if (!sample.running) stop()
        else setPosition(Math.min(duration, sample.time))
      } catch { if (current.current === entry) fail() }
    }, 160)
    return () => { cancelled = true; clearInterval(timer) }
  }, [playing, duration])

  async function toggle() {
    if (blocked || isRecording() || state === 'loading') return
    const entry = current.current ?? { controller: new AbortController(), release: claimPlayback(stop), player: undefined }
    current.current = entry
    const signal = entry.controller.signal
    try {
      if (failed && remote) {
        set('loading')
        await download(source.sessionId, source.messageId, 'voice.m4a', signal)
        if (!signal.aborted) stop()
        return
      }
      if (!entry.player) {
        set('loading')
        const player = await openAudio(source, signal)
        if (signal.aborted) return player.close()
        entry.player = player
      }
      await entry.player.control(!playing, playing ? undefined : position >= duration ? 0 : position)
      if (!signal.aborted) set(playing ? 'paused' : 'playing')
    } catch { if (!signal.aborted) fail() }
  }

  function seek(next: number) {
    if (blocked || isRecording() || state === 'loading') return
    const time = Math.max(0, Math.min(duration, next))
    setPosition(time)
    const entry = current.current
    void entry?.player?.control(playing, time).catch(() => { if (entry === current.current) fail() })
  }

  const bars = waveform?.length && waveform.length <= 48 && waveform.every(n => Number.isInteger(n) && n >= 0 && n <= 31)
    ? waveform : Array<number>(36).fill(3)
  const label = failed && remote ? 'Скачать голосовое сообщение' : playing ? 'Пауза' : 'Воспроизвести голосовое сообщение'
  const value = clock(position) + ' из ' + clock(duration)
  return <View style={{ width: remote ? 228 : '100%', maxWidth: '100%', flexDirection: 'row', gap: 8, alignItems: 'center' }}>
    <Pressable {...menu} accessibilityRole="button" accessibilityLabel={label}
      accessibilityValue={{ text: [details, value].filter(Boolean).join(', ') }}
      disabled={blocked || state === 'loading'} onLongPress={onLongPress} onPress={() => void toggle()}
      style={{ width: 44, height: 44, borderRadius: 22, alignItems: 'center', justifyContent: 'center',
        backgroundColor: blocked ? colors.disabled : colors.accent }}>
      {state === 'loading' ? <Spinner color={colors.onAccent} /> : <SymbolIcon
        icon={failed && remote ? Download : playing ? Pause : Play}
        symbol={failed && remote ? 'arrow.down' : playing ? 'pause.fill' : 'play.fill'} color={colors.onAccent} size={20} />}
    </Pressable>
    <View style={{ flex: 1, minWidth: 0 }}>
      <View accessible accessibilityRole="adjustable" accessibilityLabel="Позиция воспроизведения"
        accessibilityValue={{ min: 0, max: Math.ceil(duration), now: Math.floor(position), text: value }}
        accessibilityActions={[{ name: 'increment' }, { name: 'decrement' }]}
        onAccessibilityAction={e => seek(position + (e.nativeEvent.actionName === 'increment' ? 5 : -5))}
        onLayout={e => { width.current = Math.max(1, e.nativeEvent.layout.width) }}
        onResponderTerminationRequest={() => false}
        onStartShouldSetResponder={() => true}
        onResponderGrant={e => seek(e.nativeEvent.locationX / width.current * duration)}
        onResponderMove={e => seek(e.nativeEvent.locationX / width.current * duration)}
        {...(Platform.OS === 'web' && { tabIndex: 0, onKeyDown: (e: Parameters<NonNullable<ViewProps['onKeyDown']>>[0]) => {
          const key = e.nativeEvent.key
          if (key !== 'ArrowLeft' && key !== 'ArrowRight') return
          e.preventDefault()
          seek(position + (key === 'ArrowLeft' ? -5 : 5))
        } })}
        style={{ flexDirection: 'row', height: 28, alignItems: 'center', gap: 1 }}>
        {bars.map((bar, i) => <View key={i} pointerEvents="none" style={{ flex: 1, borderRadius: 2,
          height: 3 + bar * .74, backgroundColor: colors.accent, opacity: position && i / bars.length <= position / duration ? 1 : .45 }} />)}
      </View>
      <AppText variant="caption" tone={failed ? 'danger' : 'secondary'} numberOfLines={1}
        style={{ fontVariant: ['tabular-nums'] }}>{failed ? (remote ? 'Скачать запись' : 'Ошибка воспроизведения') :
          position ? clock(position) + ' / ' + clock(duration) : clock(duration)}</AppText>
    </View>
  </View>
}
