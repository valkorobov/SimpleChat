import { requireOptionalNativeModule } from 'expo'
import { randomUUID } from 'expo-crypto'
import { File } from 'expo-file-system'
import { api } from '../../api/transport'
import type { Recording, Playback, Source } from './model'

type Bridge = {
  voicePermission(): Promise<boolean>
  voiceFeedback(): Promise<void>
  voicePath(): Promise<string>
  voiceStart(id: string, uri: string | null): Promise<void>
  voiceStatus(id: string): Promise<{ time: number; running: number; level?: number }>
  voiceControl(id: string, play: boolean, position: number): Promise<void>
  voiceFinish(id: string): Promise<{ uri: string; duration: number; size: number }>
  voiceClear(id: string): Promise<void>
}

const audio = requireOptionalNativeModule<Bridge>('ChatInteractions')
export const canRecord = () => !!audio?.voiceStart
export const feedback = () => { void audio?.voiceFeedback().catch(() => {}) }

export async function record(signal: AbortSignal): Promise<Recording> {
  if (!audio || !await audio.voicePermission()) throw new Error('permission')
  if (signal.aborted) throw new Error('cancelled')
  const id = randomUUID()
  const bridge = audio
  await bridge.voiceStart(id, null)
  return {
    async status() {
      const sample = await bridge.voiceStatus(id)
      return { time: sample.time, level: sample.level ?? 0, running: !!sample.running }
    },
    cancel() { void bridge.voiceClear(id) },
    async finish() {
      const { uri, duration, size } = await bridge.voiceFinish(id)
      return { file: { name: 'voice.m4a', uri, size, mime: 'audio/mp4' }, duration }
    },
  }
}

export async function openAudio(source: Source, signal: AbortSignal): Promise<Playback> {
  if (!audio?.voiceStart) throw new Error('unsupported')
  const bridge = audio
  const id = randomUUID()
  let file: File | undefined
  function close() {
    void bridge.voiceClear(id)
    try { if (file?.exists) file.delete() } catch { /* Reclaimed by iOS. */ }
  }
  try {
    let uri: string
    if ('uri' in source) uri = source.uri
    else {
      const remote = api.mediaSource(source.sessionId, source.messageId)
      uri = await bridge.voicePath()
      file = new File(uri)
      await File.downloadFileAsync(remote.uri, file, { headers: remote.headers, signal })
      if (api.current()?.session_id !== source.sessionId) throw new Error('session_changed')
    }
    if (signal.aborted) throw new Error('cancelled')
    await bridge.voiceStart(id, uri)
    return {
      async status() {
        const sample = await bridge.voiceStatus(id)
        return { time: sample.time, running: !!sample.running }
      },
      control: (play, position) => bridge.voiceControl(id, play, position ?? -1),
      close,
    }
  } catch (error) { close(); throw error }
}
