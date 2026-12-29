import { useEffect, useMemo, useRef, useState } from 'react'
import { openMedia } from './mediaEngine'
import { idleMedia, mediaUnavailable, type Engine, type MediaCommands, type RoomMedia, type RoomMediaOptions } from './mediaTypes'

export { CameraPreview, MediaVideo } from './mediaEngine'
export type { MediaParticipant, RoomMedia, RoomMediaOptions } from './mediaTypes'

// The grant identifies one session. Changing UI switches during the call
// must not reconnect the SDK or re-apply the devices selected before entry.
export function useRoomMedia(options: RoomMediaOptions | null): RoomMedia {
  const [snapshot, setSnapshot] = useState(idleMedia)
  const current = useRef<Engine | null>(null)
  const latest = useRef(options)
  latest.current = options
  useEffect(() => {
    const start = latest.current
    if (!start) {
      setSnapshot(idleMedia)
      return
    }
    let alive = true
    setSnapshot({ ...idleMedia, state: 'connecting' })
    const session = openMedia(start, state => {
      if (!alive) return
      setSnapshot(old => ({ ...old, ...state }))
      if (state.state === 'failed') {
        alive = false
        latest.current?.onDisconnect?.()
      }
    })
    current.current = session
    return () => {
      alive = false
      current.current = null
      session.close()
    }
  }, [options?.url, options?.token])

  const commands = useMemo<MediaCommands>(() => {
    const get = () => {
      if (!current.current) throw new Error(mediaUnavailable)
      return current.current
    }
    return {
      setMic: async on => get().setMic(on),
      setCamera: async on => get().setCamera(on),
      switchCamera: async () => get().switchCamera(),
      setSharing: async (on, viewers) => get().setSharing(on, viewers),
      acceptScreen: async (id, on) => get().acceptScreen(id, on),
      enterPiP: async id => get().enterPiP(id),
      playAudio: async () => get().playAudio(),
    }
  }, [])
  return { ...snapshot, ...commands }
}
