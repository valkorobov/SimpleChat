import type { Participant, RemoteTrack, Room, Track } from 'livekit-client'
import { useEffect, useRef } from 'react'
import { View } from 'react-native'
import {
  cameraUnavailable, idleMedia, mediaUnavailable, micUnavailable, screenUnavailable,
  type Engine, type MediaParticipant, type PreviewProps, type Publish, type RoomMediaOptions, type VideoProps,
} from './mediaTypes'
import { cameraCapture, groupPublishDefaults, limitVideoCapture, previewVideo, screenCapture } from './videoQuality'

type Tile = {
  identity: string
  screen: boolean
  element: HTMLVideoElement
  track?: Track
}

// Renderers may mount in the grid, a pinned view or a mini window. A
// subscription belongs to the room, not to the first component that mounted.
const tiles = new Set<Tile>()
let refreshTiles: (() => void) | undefined
const fill = { width: '100%', height: '100%' }

function attach(tile: Tile, track?: Track) {
  if (tile.track === track) return
  tile.track?.detach(tile.element)
  tile.track = track
  track?.attach(tile.element)
}

export function MediaVideo({ identity, screen = false, style }: VideoProps) {
  const ref = useRef<HTMLVideoElement>(null)
  useEffect(() => {
    const tile = { identity, screen, element: ref.current! }
    tiles.add(tile)
    refreshTiles?.()
    return () => {
      tiles.delete(tile)
      attach(tile)
      refreshTiles?.()
    }
  }, [identity, screen])
  return <View style={style}>
    <video muted autoPlay playsInline aria-hidden ref={ref}
      style={{ ...fill, objectFit: screen ? 'contain' : 'cover' }}/>
  </View>
}

export function CameraPreview({ style, onError }: PreviewProps) {
  const ref = useRef<HTMLVideoElement>(null)
  const error = useRef(onError)
  error.current = onError
  useEffect(() => {
    const video = ref.current!
    let stopped = false
    function stop() {
      stopped = true
      const stream = video.srcObject as MediaStream | null
      stream?.getTracks().forEach(track => track.stop())
      video.srcObject = null
    }
    function checkVisibility() {
      if (document.hidden) {
        stop()
        error.current?.('Камера выключена при сворачивании.')
      }
    }
    document.addEventListener('visibilitychange', checkVisibility)
    void (async () => {
      try {
        if (document.hidden) return checkVisibility()
        const stream = await navigator.mediaDevices.getUserMedia({ audio: false, video: previewVideo })
        if (stopped || document.hidden) stream.getTracks().forEach(track => track.stop())
        else video.srcObject = stream
      } catch {
        if (!stopped) error.current?.(cameraUnavailable)
      }
    })()
    return () => {
      document.removeEventListener('visibilitychange', checkVisibility)
      stop()
    }
  }, [])
  return <View style={style}>
    <video autoPlay muted playsInline aria-hidden ref={ref}
      style={{ ...fill, objectFit: 'cover', transform: 'scaleX(-1)' }}/>
  </View>
}

export function openMedia(start: RoomMediaOptions, publish: Publish): Engine {
  let room: Room | undefined
  let closed = false
  let front = true
  let watchers = new Set<string>()
  const watching = new Set<string>()
  const sounds = new Map<RemoteTrack, HTMLMediaElement>()
  let sharing = false
  let screenGeneration = 0
  let permissions = ''
  let render = () => {}
  let syncPermissions = () => {}

  function connected() {
    if (!room || room.state !== 'connected' || closed) throw new Error(mediaUnavailable)
    return room
  }
  function detachAudio(track: RemoteTrack) {
    const el = sounds.get(track)
    if (!el) return
    track.detach(el)
    el.remove()
    sounds.delete(track)
  }
  function close() {
    if (closed) return
    closed = true
    ++screenGeneration
    document.removeEventListener('visibilitychange', hide)
    if (refreshTiles === render) {
      refreshTiles = undefined
      tiles.forEach(tile => attach(tile))
    }
    for (const track of sounds.keys()) detachAudio(track)
    room?.localParticipant.trackPublications.forEach(pub => pub.track?.stop())
    void room?.dispose().catch(() => {})
  }
  function fail() {
    if (closed) return
    close()
    publish({ ...idleMedia, state: 'failed', error: mediaUnavailable })
  }
  function hide() {
    if (!document.hidden || !room) return
    if (room.localParticipant.isCameraEnabled) void setCamera(false).catch(() => {
      for (const pub of room?.localParticipant.trackPublications.values() ?? []) {
        if (pub.source === 'camera') pub.track?.stop()
      }
    })
    if (sharing) void setSharing(false).catch(() => {})
  }
  async function setMic(on: boolean) {
    const local = connected().localParticipant
    try {
      const pub = await local.setMicrophoneEnabled(on, { echoCancellation: true, noiseSuppression: true })
      if (closed) pub?.track?.stop()
    } catch { throw new Error(micUnavailable) }
  }
  async function setCamera(on: boolean) {
    if (!room || (on && (sharing || document.hidden))) throw new Error(cameraUnavailable)
    const local = room.localParticipant
    try {
      const pub = await local.setCameraEnabled(on, cameraCapture(front))
      if (on && pub?.videoTrack && !closed) await limitVideoCapture(pub.videoTrack.mediaStreamTrack)
      if (closed) pub?.track?.stop()
      else if (on && document.hidden) await local.setCameraEnabled(false)
      render()
    } catch {
      if (on && local.isCameraEnabled) await local.setCameraEnabled(false).catch(() => {})
      throw new Error(cameraUnavailable)
    }
  }
  async function setSharing(on: boolean, viewers: string[] = []) {
    if (!room) throw new Error(mediaUnavailable)
    const local = room.localParticipant
    if (!on) {
      ++screenGeneration
      sharing = false
      watchers.clear()
      syncPermissions()
      // End capture synchronously even when the signal connection was lost.
      for (const pub of local.trackPublications.values()) {
        if (pub.source === 'screen_share') pub.track?.stop()
      }
      await local.setScreenShareEnabled(false)
      render()
      return
    }
    if (!viewers.length || document.hidden) throw new Error(screenUnavailable)
    connected()
    watchers = new Set(viewers)
    // Restrict *before* capturing. Late joiners start with no screen grant.
    syncPermissions()
    if (sharing) return
    sharing = true
    const generation = ++screenGeneration
    try {
      // Invoke getDisplayMedia inside the initiating gesture. Do not await
      // any permission requests or HTTP round trips before the picker.
      const [display, ...other] = await local.createScreenTracks(screenCapture)
      other.forEach(t => t.stop())
      const cancelled = () => generation !== screenGeneration || closed || document.hidden
      try {
        if (cancelled()) return display.stop()
        await Promise.all([
          limitVideoCapture(display.mediaStreamTrack),
          local.isCameraEnabled ? local.setCameraEnabled(false) : undefined,
        ])
        if (cancelled()) return display.stop()
        await local.publishTrack(display)
        if (cancelled()) {
          display.stop()
          if (!closed) await local.unpublishTrack(display)
        }
      } catch (error) {
        display.stop()
        throw error
      }
      render()
    } catch {
      if (generation === screenGeneration) await setSharing(false).catch(() => {})
      throw new Error(screenUnavailable)
    }
  }

  async function join() {
    const { Room, RoomEvent, Track, setLogLevel, LogLevel, VideoPreset } = await import('livekit-client')
    if (closed) return
    setLogLevel(LogLevel.silent)
    const session = room = new Room({
      adaptiveStream: { pauseVideoInBackground: true },
      dynacast: true,
      videoCaptureDefaults: cameraCapture(true),
      publishDefaults: groupPublishDefaults(VideoPreset),
    })
    const me = session.localParticipant
    const { Camera, Microphone, ScreenShare } = Track.Source

    syncPermissions = () => {
      if (closed || session.state !== 'connected') return
      const general = [...me.trackPublications.values()]
        .filter(p => p.source === Camera || p.source === Microphone).map(p => p.trackSid)
      const grants = [...session.remoteParticipants.keys()].map(participantIdentity => ({
        participantIdentity, allowAll: watchers.has(participantIdentity), allowedTrackSids: general,
      }))
      const next = JSON.stringify(grants)
      if (next === permissions) return
      permissions = next
      me.setTrackSubscriptionPermissions(false, grants)
    }

    function snapshot(p: Participant): MediaParticipant {
      return {
        identity: p.identity, local: p.isLocal, speaking: p.isSpeaking, mic: p.isMicrophoneEnabled,
        camera: p.isCameraEnabled, sharing: p.isScreenShareEnabled, quality: p.connectionQuality,
        watching: watching.has(p.identity) && !!p.getTrackPublication(ScreenShare)?.isSubscribed,
      }
    }

    render = () => {
      if (closed || session.state !== 'connected') return
      syncPermissions()
      for (const [id, participant] of session.remoteParticipants) {
        for (const pub of participant.trackPublications.values()) {
          const subscribe = pub.source === Microphone ||
            (pub.source === Camera && [...tiles].some(t => !t.screen && t.identity === id)) ||
            (pub.source === ScreenShare && watching.has(id))
          if (pub.isDesired !== subscribe) pub.setSubscribed(subscribe)
        }
      }
      for (const tile of tiles) {
        const p = tile.identity === me.identity ? me : session.remoteParticipants.get(tile.identity)
        const pub = p?.getTrackPublication(tile.screen ? ScreenShare : Camera)
        const allowed = !tile.screen || p?.isLocal || watching.has(tile.identity)
        tile.element.style.transform = p?.isLocal && front && !tile.screen ? 'scaleX(-1)' : ''
        attach(tile, allowed && !pub?.isMuted ? pub?.track : undefined)
      }
      publish({
        state: 'connected', participants: [me, ...session.remoteParticipants.values()].map(snapshot),
        mic: me.isMicrophoneEnabled, camera: me.isCameraEnabled, sharing: me.isScreenShareEnabled,
        audioBlocked: !session.canPlaybackAudio,
        canShare: !!navigator.mediaDevices?.getDisplayMedia, canPiP: !!document.pictureInPictureEnabled,
      })
    }
    refreshTiles = render
    function reconnecting() {
      if (closed) return
      permissions = ''
      watching.clear()
      if (sharing) void setSharing(false).catch(() => {})
      publish({ state: 'reconnecting', sharing: false })
    }
    session
      .on(RoomEvent.Disconnected, fail)
      .on(RoomEvent.Reconnecting, reconnecting)
      .on(RoomEvent.SignalReconnecting, reconnecting)
      .on(RoomEvent.Reconnected, render)
      .on(RoomEvent.ParticipantConnected, render)
      .on(RoomEvent.ParticipantDisconnected, p => {
        watchers.delete(p.identity)
        watching.delete(p.identity)
        render()
      })
      .on(RoomEvent.LocalTrackPublished, render)
      .on(RoomEvent.LocalTrackUnpublished, pub => {
        if (pub.source === ScreenShare) {
          sharing = false
          watchers.clear()
        }
        render()
      })
      .on(RoomEvent.TrackPublished, render)
      .on(RoomEvent.TrackUnpublished, (pub, p) => {
        if (pub.source === ScreenShare) watching.delete(p.identity)
        render()
      })
      .on(RoomEvent.TrackMuted, render)
      .on(RoomEvent.TrackUnmuted, render)
      .on(RoomEvent.ActiveSpeakersChanged, render)
      .on(RoomEvent.ConnectionQualityChanged, render)
      .on(RoomEvent.AudioPlaybackStatusChanged, render)
      .on(RoomEvent.TrackSubscribed, (track, pub) => {
        if (!closed && pub.source === Microphone && !sounds.has(track)) {
          const el = track.attach()
          el.hidden = true
          document.body.appendChild(el)
          sounds.set(track, el)
        }
        render()
      })
      .on(RoomEvent.TrackUnsubscribed, track => { detachAudio(track); render() })

    document.addEventListener('visibilitychange', hide)
    await session.connect(start.url, start.token, { autoSubscribe: false })
    if (closed) return
    render()
    if (start.mic) await setMic(true).catch(() => publish({ error: micUnavailable }))
    if (start.camera && !closed && !document.hidden) {
      await setCamera(true).catch(() => publish({ error: cameraUnavailable }))
    }
  }
  void join().catch(fail)

  return {
    close, setMic, setCamera, setSharing,
    updateViewers: viewers => sharing ? setSharing(true, viewers) : Promise.resolve(),
    async switchCamera() {
      const local = connected().localParticipant
      const track = [...local.videoTrackPublications.values()].find(p => p.source === 'camera')?.videoTrack
      if (!track || !local.isCameraEnabled || document.hidden) throw new Error(cameraUnavailable)
      try {
        await track.restartTrack(cameraCapture(!front))
        await limitVideoCapture(track.mediaStreamTrack)
        front = !front
        if (closed || document.hidden) track.stop()
        render()
      } catch { throw new Error(cameraUnavailable) }
    },
    async acceptScreen(identity, on) {
      if (on) watching.add(identity)
      else watching.delete(identity)
      render()
    },
    async enterPiP(identity) {
      const tile = [...tiles].find(t => !t.screen && t.identity === identity)
      if (!tile?.element.requestPictureInPicture) throw new Error('Мини-окно недоступно.')
      await tile.element.requestPictureInPicture()
    },
    async playAudio() { await connected().startAudio() },
  }
}
