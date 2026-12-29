import type { Quality } from './model.ts'

// Upper bounds for one outgoing camera or screen video, in bits/s and frames/s.
export const MAX_VIDEO_BITRATE = 50_000_000
export const MAX_VIDEO_FPS = 120
export const MAX_VIDEO_WIDTH = 3840
export const MAX_VIDEO_HEIGHT = 2160

// Keep text readable on weak connections by lowering screen FPS before size.
export const videoLevels = [
  { width: MAX_VIDEO_WIDTH, height: MAX_VIDEO_HEIGHT, fps: MAX_VIDEO_FPS, bitrate: MAX_VIDEO_BITRATE,
    screenWidth: MAX_VIDEO_WIDTH, screenFps: MAX_VIDEO_FPS },
  { width: 2560, height: 1440, fps: 60, bitrate: 16_000_000, screenWidth: 2560, screenFps: 60 },
  { width: 1920, height: 1080, fps: 60, bitrate: 6_000_000, screenWidth: 1920, screenFps: 60 },
  { width: 1280, height: 720, fps: 30, bitrate: 1_500_000, screenWidth: 1280, screenFps: 15 },
  { width: 854, height: 480, fps: 24, bitrate: 750_000, screenWidth: 1280, screenFps: 10 },
  { width: 640, height: 360, fps: 15, bitrate: 360_000, screenWidth: 854, screenFps: 6 },
] as const

export type VideoLevel = typeof videoLevels[number]
export const qualityIndex: Record<Quality, number> = {
  auto: 0, '1440p': 1, '1080p': 2, '720p': 3, '480p': 4, '360p': 5,
}
