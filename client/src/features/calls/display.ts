import { features } from './features.ts'
import { MAX_VIDEO_FPS, MAX_VIDEO_WIDTH } from './videoLimits.ts'

// Some desktop browsers expose an explicit lock signal. Otherwise stop
// when SimpleChat leaves the foreground, including during source selection.
interface LockObserver extends EventTarget {
  screenState?: 'locked' | 'unlocked'
  start(options: { signal: AbortSignal }): Promise<void>
}
type Detector = { new(): LockObserver; requestPermission(): Promise<PermissionState> }

export class DisplayGuard {
  private observing = false
  private controller = new AbortController()

  get canHide() { return this.observing }

  async start(stop: () => void) {
    const { IdleDetector } = window as Window & { IdleDetector?: Detector }
    const { signal } = this.controller
    if (!IdleDetector) return
    try {
      if (await IdleDetector.requestPermission() !== 'granted' || signal.aborted) return
      const detector = new IdleDetector()
      const check = () => { if (!signal.aborted && detector.screenState === 'locked') stop() }
      detector.addEventListener('change', check, { signal })
      await detector.start({ signal })
      check()
      this.observing = !signal.aborted && detector.screenState === 'unlocked'
    } catch { /* Without a lock signal, only allow foreground sharing. */ }
  }

  close() {
    this.observing = false
    this.controller.abort()
  }
}

export function canShare() {
  return features.share && typeof navigator.mediaDevices?.getDisplayMedia === 'function'
}

export async function captureDisplay() {
  const stream = await navigator.mediaDevices.getDisplayMedia({
    // The chosen surface can be portrait. Fit the short edge after selection.
    video: {
      width: { ideal: MAX_VIDEO_WIDTH, max: MAX_VIDEO_WIDTH },
      height: { ideal: MAX_VIDEO_WIDTH, max: MAX_VIDEO_WIDTH },
      frameRate: { ideal: MAX_VIDEO_FPS, max: MAX_VIDEO_FPS },
    },
    audio: false,
  })
  for (const track of stream.getAudioTracks()) { track.stop(); stream.removeTrack(track) }
  const track = stream.getVideoTracks()[0]
  if (!track || track.readyState === 'ended') {
    for (const item of stream.getTracks()) item.stop()
    throw Error('Display closed')
  }
  track.contentHint = 'detail'
  return { stream, track }
}
