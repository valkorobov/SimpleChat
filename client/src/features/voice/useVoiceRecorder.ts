import { usePreventRemove } from 'expo-router'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Alert, AppState, Platform } from 'react-native'
import { releaseFile } from '../../platform/files'
import { MiB } from '../../sync/media'
import { canRecord, feedback, record } from './audio'
import { holdDelay, levels, limitSeconds, lockRecording, movement, stopPlayback, type Clip, type Recording } from './model'

type Options = {
  leaveVoice: React.RefObject<((leave: () => void) => void) | null>
  uploading: boolean
  identity: string
  available: boolean
  interrupt: boolean
  online: boolean
  begin(): void
  commit(clip: Clip): void
}
type Phase = 'idle' | 'waiting' | 'holding' | 'locked' | 'finishing' | 'preview'
type Attempt = {
  controller: AbortController
  samples: number[]
  recording?: Recording
  timer?: ReturnType<typeof setInterval>
  clip?: Clip
  mode: Phase
  interrupted?: boolean
}
type Touch = { x: number; y: number; timer?: ReturnType<typeof setTimeout>; consumed: boolean }

export function useVoiceRecorder(options: Options) {
  const [phase, setPhase] = useState<Phase>('idle')
  const [meter, setMeter] = useState({ time: 0, level: 0 })
  const [offset, setOffset] = useState({ x: 0, y: 0 })
  const [notice, setNotice] = useState('')
  const session = useRef<Attempt | undefined>(undefined)
  const touch = useRef<Touch | undefined>(undefined)
  const latest = useRef(options)
  const enabled = options.available && !options.interrupt && options.online && canRecord()
  useLayoutEffect(() => { latest.current = options })

  function forgetTouch() {
    clearTimeout(touch.current?.timer)
    touch.current = undefined
  }

  function cancel(reason = '') {
    forgetTouch()
    const active = session.current
    session.current = undefined
    if (active) {
      clearInterval(active.timer)
      active.controller.abort()
      active.recording?.cancel()
      if (active.clip) releaseFile(active.clip.file)
    }
    setPhase('idle')
    setNotice(reason)
  }

  function send() {
    const current = session.current
    if (!current?.clip) return
    if (!latest.current.online) return setNotice('Нет сети. Отправьте запись после подключения.')
    if (latest.current.interrupt || !latest.current.available) return
    const clip = current.clip
    current.clip = undefined
    stopPlayback()
    cancel()
    latest.current.commit(clip)
  }

  async function finish(action: 'preview' | 'send') {
    forgetTouch()
    const active = session.current
    if (!active || active.mode === 'finishing' || active.mode === 'preview') return
    if (!active.recording) return cancel('Для записи удерживайте кнопку ещё раз')
    clearInterval(active.timer)
    const input = active.recording
    active.recording = undefined
    setPhase(active.mode = 'finishing')
    try {
      const result = await input.finish()
      if (session.current !== active) return releaseFile(result.file)
      active.clip = { ...result, waveform: levels(active.samples) }
      if (result.duration < 1 || !result.file.size) return cancel('Удерживайте дольше секунды')
      if (result.file.size > 10 * MiB) return cancel('Запись больше 10 МиБ. Запишите короче.')
      active.controller.abort()
      setPhase(active.mode = 'preview')
      if (action === 'send' && !active.interrupted && result.duration < limitSeconds) send()
    } catch (error) {
      if (session.current === active) cancel(error instanceof Error && error.message === 'size' ?
        'Запись больше 10 МиБ. Запишите короче.' : 'Запись прервана. Попробуйте ещё раз.')
    }
  }

  function interrupt() {
    forgetTouch()
    const active = session.current
    if (!active) return
    active.interrupted = true
    if (active.mode === 'waiting') cancel()
    else void finish('preview')
  }

  async function start(locked: boolean) {
    const opts = latest.current
    if (session.current || !opts.available || !opts.online || opts.interrupt || !canRecord()) return
    const active: Attempt = { controller: new AbortController(), samples: [], mode: 'waiting' }
    if (!lockRecording(active.controller.signal)) return
    session.current = active
    opts.begin()
    setOffset({ x: 0, y: 0 })
    setNotice('')
    setMeter({ time: 0, level: 0 })
    setPhase('waiting')
    try {
      const input = await record(active.controller.signal)
      if (session.current !== active) return input.cancel()
      active.recording = input
      setPhase(active.mode = locked ? 'locked' : 'holding')
      feedback()
      let polling = false
      active.timer = setInterval(async () => {
        if (polling) return
        polling = true
        try {
          const sample = await input.status()
          if (active.recording !== input || session.current !== active) return
          if (!sample.running || sample.time >= limitSeconds - .1) return interrupt()
          active.samples.push(sample.level)
          setMeter(sample)
        } catch { if (session.current === active) interrupt() }
        finally { polling = false }
      }, 100)
    } catch (error) {
      if (session.current === active) cancel(error instanceof Error && ['NotAllowedError', 'permission'].includes(error.name === 'Error' ? error.message : error.name)
        ? 'Разрешите доступ к микрофону в настройках.' : 'Микрофон недоступен. Проверьте подключение.')
    }
  }

  function down(x: number, y: number) {
    if (touch.current) return interrupt()
    if (!enabled || session.current) return
    const point: Touch = { x, y, consumed: false }
    touch.current = point
    point.timer = setTimeout(() => {
      if (touch.current !== point) return
      point.consumed = true
      void start(false)
    }, holdDelay)
  }
  function move(x: number, y: number) {
    const point = touch.current
    if (!point) return
    const dx = x - point.x, dy = y - point.y
    const decision = movement(dx, dy)
    if (!point.consumed) {
      if (decision !== 'send') forgetTouch()
      return
    }
    const active = session.current
    if (decision === 'cancel') return cancel()
    if (!active || active.mode !== 'holding') return
    if (decision === 'lock') {
      forgetTouch()
      setPhase(active.mode = 'locked')
      feedback()
    } else setOffset({ x: Math.min(0, dx), y: Math.min(0, dy) })
  }
  function up(x: number, y: number, tap: () => void) {
    move(x, y)
    const point = touch.current
    if (!point) return
    forgetTouch()
    if (!point.consumed) return tap()
    void finish(movement(x - point.x, y - point.y) === 'send' ? 'send' : 'preview')
  }

  function confirmDiscard(leave: () => void) {
    if (!session.current && !latest.current.uploading) return leave()
    interrupt()
    const discard = () => { cancel(); leave() }
    const title = latest.current.uploading ? 'Отменить отправку записи и выйти из чата?' : 'Удалить запись и выйти из чата?'
    if (Platform.OS === 'web') {
      if (window.confirm(title)) discard()
    } else {
      Alert.alert(title, undefined, [
        { text: 'Остаться', style: 'cancel' },
        { text: 'Удалить', style: 'destructive', onPress: discard },
      ])
    }
  }
  const unsaved = phase !== 'idle' || options.uploading
  usePreventRemove(unsaved, ({ repeat }) => confirmDiscard(repeat))
  const { leaveVoice } = options
  useLayoutEffect(() => {
    if (!unsaved) return
    leaveVoice.current = confirmDiscard
    return () => { if (leaveVoice.current === confirmDiscard) leaveVoice.current = null }
  }, [unsaved, leaveVoice])
  useLayoutEffect(() => () => cancel(), [options.identity])
  useLayoutEffect(() => { if (options.interrupt) interrupt() }, [options.interrupt])
  useEffect(() => {
    const subscription = AppState.addEventListener('change', state => {
      if (state === 'background' || (state === 'inactive' && session.current?.mode !== 'waiting')) interrupt()
    })
    const key = (e: KeyboardEvent) => {
      if (session.current && e.key === 'Escape') {
        e.preventDefault()
        e.stopPropagation()
        cancel()
      }
    }
    if (Platform.OS === 'web') {
      window.addEventListener('blur', interrupt)
      window.addEventListener('keydown', key, true)
    }
    return () => {
      subscription.remove()
      if (Platform.OS === 'web') {
        window.removeEventListener('blur', interrupt)
        window.removeEventListener('keydown', key, true)
      }
    }
  }, [])
  useEffect(() => {
    if (!notice) return
    const timer = setTimeout(() => setNotice(''), 3500)
    return () => clearTimeout(timer)
  }, [notice])
  return {
    enabled, phase, busy: phase !== 'idle', meter, offset, notice, clip: session.current?.clip,
    down, move, up, lost: () => { if (touch.current) interrupt() },
    cancel: () => cancel(), start: () => void start(true),
    hint: () => setNotice('Удерживайте для записи'),
    stop: () => void finish('preview'),
    send: () => phase === 'preview' ? send() : void finish('send'),
    pending: () => !!session.current,
  }
}

export type Recorder = ReturnType<typeof useVoiceRecorder>
