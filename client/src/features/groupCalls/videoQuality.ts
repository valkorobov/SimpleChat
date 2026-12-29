import type { TrackPublishDefaults, VideoCaptureOptions, VideoPreset } from 'livekit-client'
import { MAX_VIDEO_BITRATE, MAX_VIDEO_FPS, MAX_VIDEO_HEIGHT, MAX_VIDEO_WIDTH } from '../calls/videoLimits.ts'

export const previewVideo = {
  facingMode: 'user',
  width: { ideal: 640 }, height: { ideal: 360 }, frameRate: { ideal: 15, max: 30 },
}

export function cameraCapture(front: boolean): VideoCaptureOptions {
  // LiveKit passes numeric resolution fields as ideal getUserMedia constraints.
  // A camera that tops out at 720p or 1080p can still deliver high frame rates.
  return {
    facingMode: front ? 'user' : 'environment',
    resolution: { width: MAX_VIDEO_WIDTH, height: MAX_VIDEO_HEIGHT },
    frameRate: { ideal: MAX_VIDEO_FPS, max: MAX_VIDEO_FPS },
  }
}

// The picker may return a tall window even on a landscape monitor. Accept
// either orientation, then constrain the selected surface before publication.
export const screenCapture = {
  audio: false,
  resolution: { width: MAX_VIDEO_WIDTH, height: MAX_VIDEO_WIDTH, frameRate: MAX_VIDEO_FPS },
}

export async function limitVideoCapture(track: MediaStreamTrack) {
  const { width = 0, height = 0, frameRate = 0 } = track.getSettings()
  const portrait = height > width
  const maxWidth = portrait ? MAX_VIDEO_HEIGHT : MAX_VIDEO_WIDTH
  const maxHeight = portrait ? MAX_VIDEO_WIDTH : MAX_VIDEO_HEIGHT
  if (width <= maxWidth && height <= maxHeight && frameRate <= MAX_VIDEO_FPS) return
  await track.applyConstraints({
    width: { max: maxWidth }, height: { max: maxHeight },
    frameRate: { ideal: MAX_VIDEO_FPS, max: MAX_VIDEO_FPS },
  })
}

// Receive the constructor from the lazy SDK import. LiveKit adds both lower
// layers to the primary encoding, so all three have to fit in the same budget.
export function groupPublishDefaults(Preset: typeof VideoPreset): TrackPublishDefaults {
  const layers = [new Preset(320, 180, 150_000, 15), new Preset(640, 360, 600_000, 30)]
  const maxBitrate = MAX_VIDEO_BITRATE - layers.reduce((sum, p) => sum + p.encoding.maxBitrate, 0)
  return {
    simulcast: true, stopMicTrackOnMute: true,
    videoEncoding: { maxBitrate, maxFramerate: MAX_VIDEO_FPS },
    videoSimulcastLayers: layers,
    screenShareEncoding: { maxBitrate, maxFramerate: MAX_VIDEO_FPS },
    screenShareSimulcastLayers: layers,
  }
}
