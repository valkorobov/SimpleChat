import { api } from '../../api/transport'
import type { Recording, Playback, Source } from './model'

function format() {
  if (typeof MediaRecorder === 'undefined' || typeof navigator === 'undefined' ||
      !navigator.mediaDevices?.getUserMedia) return
  return ['audio/webm;codecs=opus', 'audio/mp4;codecs=mp4a.40.2', 'audio/mp4']
    .find(value => MediaRecorder.isTypeSupported(value))
}

export const canRecord = () => !!format()
export const feedback = () => {}

export async function record(signal: AbortSignal): Promise<Recording> {
  const mimeType = format()
  if (!mimeType) throw new Error('unsupported')
  const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
  let context: AudioContext | undefined
  function release() {
    stream.getTracks().forEach(track => track.stop())
    void context?.close().catch(() => {})
    context = undefined
  }
  try {
    if (signal.aborted) throw new Error('cancelled')
    const recorder = new MediaRecorder(stream, { mimeType, audioBitsPerSecond: 48000 })
    const parts: Blob[] = []
    let size = 0
    let failure = false
    let analyser: AnalyserNode | undefined
    try {
      context = new AudioContext()
      analyser = context.createAnalyser()
      context.createMediaStreamSource(stream).connect(analyser)
      void context.resume().catch(() => {})
    } catch { /* The recording can proceed without live metering. */ }
    const buffer = new Uint8Array(512)
    const stopped = new Promise<void>(resolve => { recorder.onstop = () => resolve() })
    recorder.onerror = () => { failure = true; stop() }
    recorder.ondataavailable = ({ data }) => {
      size += data.size
      if (size <= 10 * 1024 * 1024) parts.push(data)
      else if (recorder.state === 'recording') recorder.stop()
    }
    recorder.start(250)
    const started = performance.now()
    const time = () => (performance.now() - started) / 1000
    const cap = setTimeout(() => {
      if (recorder.state === 'recording') recorder.stop()
      release()
    }, 299900)
    function stop() {
      clearTimeout(cap)
      if (recorder.state !== 'inactive') recorder.stop()
      release()
    }
    return {
      async status() {
        let level = 0
        if (analyser && context) {
          analyser.getByteTimeDomainData(buffer)
          for (const n of buffer) level = Math.max(level, Math.abs(n - 128) / 128)
        }
        return { time: time(), level, running: !failure && recorder.state === 'recording' && stream.active }
      },
      cancel: stop,
      async finish() {
        const duration = Math.min(300, time())
        stop()
        await stopped
        if (failure || !size) throw new Error('audio')
        if (size > 10 * 1024 * 1024) throw new Error('size')
        const mime = mimeType.split(';')[0]
        const name = mime === 'audio/mp4' ? 'voice.m4a' : 'voice.webm'
        const file = new File(parts, name, { type: mime })
        return { duration, file: { name, uri: URL.createObjectURL(file), file, size, mime } }
      },
    }
  } catch (error) { release(); throw error }
}

export async function openAudio(source: Source, signal: AbortSignal): Promise<Playback> {
  let uri: string
  if ('uri' in source) uri = source.uri
  else {
    const blob = await api.request<Blob>('/messages/' + source.messageId + '/attachment?variant=content',
      { binary: true, sessionId: source.sessionId, signal, activity: true })
    if (signal.aborted || api.current()?.session_id !== source.sessionId) throw new Error('cancelled')
    uri = URL.createObjectURL(blob)
  }
  const audio = new Audio(uri)
  return {
    async control(play, position) {
      if (position !== undefined) audio.currentTime = position
      if (play) await audio.play()
      else audio.pause()
    },
    async status() {
      if (audio.error) throw new Error('audio')
      return { time: audio.currentTime, running: !audio.paused && !audio.ended }
    },
    close() {
      audio.pause()
      audio.removeAttribute('src')
      audio.load()
      if (!('uri' in source)) URL.revokeObjectURL(uri)
    },
  }
}
