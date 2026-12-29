import { requireNativeView, requireOptionalNativeModule } from 'expo'
import { useEffect, useRef } from 'react'
import { type ViewProps } from 'react-native'
import {
  cameraUnavailable, idleMedia, mediaUnavailable, micUnavailable, screenUnavailable,
  type Engine, type MediaState, type PreviewProps, type Publish, type RoomMediaOptions, type VideoProps,
} from './mediaTypes'

type NativeState = Partial<MediaState> & { generation: number }
type GroupModule = {
  addListener(event: 'snapshot', listener: (event: NativeState) => void): { remove(): void }
  open(generation: number, url: string, token: string, microphone: boolean, camera: boolean): Promise<void>
  close(generation: number): void
  microphone(generation: number, on: boolean): Promise<void>
  camera(generation: number, on: boolean): Promise<void>
  flip(generation: number): Promise<void>
  screen(generation: number, on: boolean, viewers: string[]): Promise<void>
  watch(generation: number, identity: string, on: boolean): Promise<void>
  pip(generation: number, identity: string): Promise<void>
}
const native = requireOptionalNativeModule<GroupModule>('SimpleChatGroupCalls')
const NativeVideo = native && requireNativeView<ViewProps & {
  identity: string
  screen: boolean
  preview?: boolean
  onFailure?: () => void
}>('SimpleChatGroupCalls')

export function MediaVideo({ identity, screen = false, style }: VideoProps) {
  return NativeVideo ? <NativeVideo pointerEvents="none" aria-hidden
    identity={identity} screen={screen} style={style}/> : null
}

export function CameraPreview({ style, onError }: PreviewProps) {
  const error = useRef(onError)
  error.current = onError
  useEffect(() => { if (!native) error.current?.(cameraUnavailable) }, [])
  return NativeVideo ? <NativeVideo pointerEvents="none" aria-hidden preview
    identity="" screen={false} style={style} onFailure={() => error.current?.(cameraUnavailable)}/> : null
}

let serial = 0

export function openMedia(start: RoomMediaOptions, publish: Publish): Engine {
  const id = ++serial
  let closed = false
  const listener = native?.addListener('snapshot', ({ generation, ...state }) => {
    if (!closed && generation === id) publish(state)
  })

  async function run(command: (module: GroupModule) => Promise<void>, message = mediaUnavailable) {
    if (!native || closed) throw new Error(mediaUnavailable)
    try { await command(native) } catch { throw new Error(message) }
  }
  void run(module => module.open(id, start.url, start.token, start.mic, start.camera)).catch(() => {
    if (!closed) publish({ ...idleMedia, state: 'failed', error: mediaUnavailable })
  })

  return {
    close() {
      closed = true
      listener?.remove()
      native?.close(id)
    },
    setMic: on => run(module => module.microphone(id, on), micUnavailable),
    setCamera: on => run(module => module.camera(id, on), cameraUnavailable),
    switchCamera: () => run(module => module.flip(id), cameraUnavailable),
    setSharing: (on, viewers = []) => run(module => module.screen(id, on, viewers), screenUnavailable),
    acceptScreen: (identity, on) => run(module => module.watch(id, identity, on), screenUnavailable),
    enterPiP: identity => run(module => module.pip(id, identity), 'Мини-окно недоступно.'),
    playAudio: async () => {},
  }
}
