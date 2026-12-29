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
  open(generation: number, url: string, token: string, microphone: boolean, camera: boolean,
    binding?: string, startedAt?: number): Promise<void>
  queue?(generation: number, count: number): void
  updateViewers?(generation: number, viewers: string[]): Promise<void>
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
  let ready = false
  let initialQueue: { count: number; time: number } | undefined
  const listener = native?.addListener('snapshot', ({ generation, ...state }) => {
    if (closed || generation !== id) return
    // The first Calls snapshot can arrive before open creates a native session.
    // Only buffer it for one room refresh interval and never replay it on reconnect.
    if (!ready && state.state === 'connected') {
      ready = true
      if (initialQueue && Date.now() - initialQueue.time < 10_000) native?.queue?.(id, initialQueue.count)
      initialQueue = undefined
    }
    publish(state)
  })

  async function run(command: (module: GroupModule) => Promise<void>, message = mediaUnavailable) {
    if (!native || closed) throw new Error(mediaUnavailable)
    try { await command(native) } catch { throw new Error(message) }
  }
  void run(module => module.queue
    ? module.open(id, start.url, start.token, start.mic, start.camera, start.binding ?? '', start.startedAt ?? Date.now() / 1000)
    : module.open(id, start.url, start.token, start.mic, start.camera)).catch(() => {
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
    updateViewers: viewers => run(module => module.updateViewers
      ? module.updateViewers(id, viewers) : module.screen(id, true, viewers), screenUnavailable),
    queue(count) {
      if (closed) return
      if (ready) native?.queue?.(id, count)
      else initialQueue = { count, time: Date.now() }
    },
    acceptScreen: (identity, on) => run(module => module.watch(id, identity, on), screenUnavailable),
    enterPiP: identity => run(module => module.pip(id, identity), 'Мини-окно недоступно.'),
    playAudio: async () => {},
  }
}
