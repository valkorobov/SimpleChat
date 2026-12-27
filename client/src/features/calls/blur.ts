import { features } from './features.ts'

export function blurAvailable() {
  return features.blur && typeof Worker !== 'undefined' && typeof OffscreenCanvas !== 'undefined' &&
    typeof createImageBitmap === 'function' && typeof HTMLCanvasElement !== 'undefined' &&
    !!HTMLCanvasElement.prototype.captureStream && typeof OffscreenCanvasRenderingContext2D !== 'undefined' &&
    'filter' in OffscreenCanvasRenderingContext2D.prototype
}

// Only this canvas can feed the encoder. It starts blank and receives only
// completed frames. One job at a time bounds memory on slower machines.
export function blurCamera(stream: MediaStream, failed: () => void) {
  if (!blurAvailable()) throw Error('Blur unavailable')
  const input = document.createElement('video')
  input.playsInline = input.muted = true
  const canvas = document.createElement('canvas')
  const context = canvas.getContext('2d', { alpha: false })
  if (!context) throw Error('No canvas')
  const { width, height } = stream.getVideoTracks()[0].getSettings()
  canvas.width = width || 1280
  canvas.height = height || 720
  const worker = new Worker('/call-effects/blur.js', { type: 'module' })
  let output: MediaStream
  try { output = canvas.captureStream(24) }
  catch (error) { worker.terminate(); throw error }
  let closed = false
  let next: ReturnType<typeof setTimeout>
  let watchdog = setTimeout(fail, 15_000)
  function stop() {
    if (closed) return
    closed = true
    clearTimeout(watchdog)
    clearTimeout(next)
    worker.terminate()
    input.srcObject = null
    output.getTracks().forEach(track => track.stop())
  }
  function fail() {
    if (closed) return
    stop()
    failed()
  }
  async function push() {
    if (closed) return
    try {
      const frame = await createImageBitmap(input)
      if (closed) return frame.close()
      worker.postMessage({ frame, time: performance.now() }, [frame])
    } catch { fail() }
  }
  worker.onerror = worker.onmessageerror = fail
  worker.onmessage = ({ data }) => {
    if (data === 'ready') {
      input.srcObject = stream
      void input.play().then(push, fail)
      return
    }
    try {
      if (closed) return
      if (canvas.width !== data.width || canvas.height !== data.height) {
        canvas.width = data.width
        canvas.height = data.height
      }
      context.drawImage(data, 0, 0)
      clearTimeout(watchdog)
      watchdog = setTimeout(fail, 4000)
      next = setTimeout(push, 1000 / 24)
    } catch { fail() }
    finally { data.close() }
  }
  return { stream: output, track: output.getVideoTracks()[0], stop }
}
