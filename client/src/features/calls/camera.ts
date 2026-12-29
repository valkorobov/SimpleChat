import { videoLevels, type VideoLevel } from './videoLimits.ts'

export type CameraInput = { front: boolean; deviceId?: string }

export function cameraError(error: unknown) {
  if (error instanceof Error && error.name === 'NotAllowedError') {
    return 'Разрешите доступ к камере в настройках сайта.'
  }
  return 'Камера недоступна. Проверьте подключение и разрешения.'
}

export function release(stream?: MediaStream) {
  stream?.getTracks().forEach(track => {
    track.onended = null
    track.stop()
  })
}

export async function nextCamera(input: CameraInput) {
  const alternate = { front: !input.front }
  if (!input.deviceId || !navigator.mediaDevices.enumerateDevices) return alternate
  const devices = await navigator.mediaDevices.enumerateDevices()
  const cameras = devices.filter(device => device.kind === 'videoinput' && device.deviceId)
  const index = cameras.findIndex(device => device.deviceId === input.deviceId)
  if (index < 0) return alternate
  if (cameras.length === 1) return
  return { ...alternate, deviceId: cameras[(index + 1) % cameras.length].deviceId }
}

export function cameraConstraints({ width, height, fps }: VideoLevel): MediaTrackConstraints {
  return {
    width: { ideal: width, max: width }, height: { ideal: height, max: height },
    frameRate: { ideal: fps, max: fps },
  }
}

// Both the preview and the sender consume this one source. Neither owns
// the capture device, so remounting a video element never restarts it.
export async function captureCamera(input?: CameraInput, limit: VideoLevel = videoLevels[0]) {
  const facingMode = input ? { exact: input.front ? 'user' : 'environment' } : { ideal: 'user' }
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: false,
    video: {
      ...(input?.deviceId ? { deviceId: { exact: input.deviceId } } : { facingMode }),
      ...cameraConstraints(limit),
    },
  })
  const track = stream.getVideoTracks()[0]
  if (!track || track.readyState === 'ended') {
    release(stream)
    throw Error('Camera closed')
  }
  const { deviceId, facingMode: facing } = track.getSettings()
  const front = facing ? facing === 'user' : input?.front ?? true
  return { stream, track, input: { deviceId, front }, limit }
}
