import type { LocalFile } from '../../sync/media'
import type { Message } from '../../api/chat'

export const holdDelay = 350
export const limitSeconds = 300

// Old clients and imported audio files may have the same MIME and filename.
// Only the server's voice marker authorizes the dedicated controls.
export function voiceAttachment(row: Message) {
  const file = row.attachment
  if (!row.deleted_at && row.kind === 'file' && file?.voice === true && file.mime === 'audio/mp4' &&
    file.duration && file.duration >= 1 && file.duration <= limitSeconds && file.size > 0 && file.size < 4 * 1024 * 1024) {
    return { duration: file.duration, waveform: file.waveform }
  }
}
export type Clip = { file: LocalFile; duration: number; waveform: number[] }
export type Sample = { time: number; level: number; running: boolean }
export type Recording = {
  status(): Promise<Sample>
  finish(): Promise<{ file: LocalFile; duration: number }>
  cancel(): void
}
export type Source = { uri: string } | { sessionId: string; messageId: string }
export type Playback = {
  control(play: boolean, position?: number): Promise<void>
  status(): Promise<{ time: number; running: boolean }>
  close(): void
}

export function movement(x: number, y: number) {
  const left = -x / 80
  const up = -y / 64
  if (left >= 1 && left >= up) return 'cancel'
  if (up >= 1) return 'lock'
  if (Math.max(Math.abs(x), Math.abs(y)) > 12) return 'preview'
  return 'send'
}

export function clock(seconds: number) {
  const time = Math.max(0, Math.floor(seconds))
  return Math.floor(time / 60) + ':' + String(time % 60).padStart(2, '0')
}

export function levels(samples: number[]) {
  const count = Math.min(48, samples.length)
  const scale = Math.max(.02, ...samples)
  return Array.from({ length: count }, (_, i) => {
    const chunk = samples.slice(Math.floor(i * samples.length / count), Math.floor((i + 1) * samples.length / count))
    return Math.round(31 * Math.max(...chunk) / scale)
  })
}

// A new playback or recording invalidates even a still-pending download.
let playing: (() => void) | undefined
export function stopPlayback() {
  const stop = playing
  playing = undefined
  stop?.()
}
export function claimPlayback(stop: () => void) {
  stopPlayback()
  playing = stop
  return () => { if (playing === stop) playing = undefined }
}

const listeners = new Set<() => void>()
let recording: AbortSignal | undefined
export function isRecording() { return !!recording }
export function observeRecording(notify: () => void) {
  listeners.add(notify)
  return () => { listeners.delete(notify) }
}
export function lockRecording(owner: AbortSignal) {
  if (recording) return false
  recording = owner
  stopPlayback()
  listeners.forEach(notify => notify())
  owner.addEventListener('abort', () => {
    recording = undefined
    listeners.forEach(notify => notify())
  }, { once: true })
  return true
}
