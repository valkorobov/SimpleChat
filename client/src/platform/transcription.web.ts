const rate = 16000
let worker: Worker | undefined
let idle: ReturnType<typeof setTimeout> | undefined
let busy = false

// A tiny module returning i8x16.splat(0). No threads or SharedArrayBuffer.
const simd = Uint8Array.of(0, 97, 115, 109, 1, 0, 0, 0, 1, 5, 1, 96, 0, 1, 123,
  3, 2, 1, 0, 10, 8, 1, 6, 0, 65, 0, 253, 15, 11)

export function supportsLocal(duration: number) {
  if (!(duration >= 1 && duration <= 300) || !globalThis.isSecureContext ||
    typeof navigator === 'undefined' || typeof Worker !== 'function' ||
    typeof OfflineAudioContext !== 'function' || typeof DecompressionStream !== 'function' ||
    !globalThis.crypto?.subtle || typeof WebAssembly === 'undefined') return false
  const hardware = navigator as Navigator & { deviceMemory?: number; connection?: { saveData?: boolean } }
  // Safari doesn't report deviceMemory. Still require the CPU and SIMD checks.
  return hardware.hardwareConcurrency >= 4 && (hardware.deviceMemory ?? 4) >= 4 &&
    !hardware.connection?.saveData && WebAssembly.validate(simd)
}

function release() {
  worker?.terminate()
  worker = undefined
}

// The caller obtains the authorized attachment. The worker receives only raw
// samples, with no session, URL, membership, or message identifier.
export async function recognizeLocal(audio: ArrayBuffer, duration: number, signal: AbortSignal): Promise<string> {
  if (signal.aborted) throw new DOMException('Cancelled', 'AbortError')
  if (busy || !supportsLocal(duration) || audio.byteLength < 12 || audio.byteLength >= 4 * 1024 ** 2 ||
    new DataView(audio).getUint32(4) !== 0x66747970) throw Error('Local transcription unavailable')
  busy = true
  clearTimeout(idle)
  try {
    return await new Promise<string>((resolve, reject) => {
      let done = false
      const processing = 10000 + Math.ceil(duration * 500)
      let timer = setTimeout(fail, worker ? processing : 60000)
      function fail() { finish() }
      function finish(text?: string) {
        if (done) return
        done = true
        clearTimeout(timer)
        signal.removeEventListener('abort', fail)
        if (worker) worker.onmessage = worker.onerror = worker.onmessageerror = null
        if (typeof text === 'string') {
          idle = setTimeout(release, 60000)
          resolve(text)
        } else {
          // A synchronous WASM call cannot process a cancellation message.
          release()
          reject(signal.aborted ? new DOMException('Cancelled', 'AbortError') : Error('Local transcription failed'))
        }
      }
      signal.addEventListener('abort', fail, { once: true })
      async function start() {
        // OfflineAudioContext resamples without microphone or playback access.
        // Media emits mono AAC. The decoder may include the final frame padding.
        const decoded = await new OfflineAudioContext(1, 1, rate).decodeAudioData(audio.slice(0))
        if (done) return
        if (decoded.numberOfChannels !== 1 || decoded.sampleRate !== rate || decoded.length < rate ||
          Math.abs(decoded.length / rate - duration) > 0.25) return fail()
        const pcm = new Float32Array(decoded.length)
        decoded.copyFromChannel(pcm, 0)
        const target = worker ??= new Worker('/asr-worker.js', { type: 'module', credentials: 'omit' })
        target.onerror = target.onmessageerror = fail
        target.onmessage = ({ data }) => {
          if (done) return
          if (data === true) {
            clearTimeout(timer)
            timer = setTimeout(fail, processing)
          } else finish(typeof data === 'string' ? data : undefined)
        }
        target.postMessage(pcm, [pcm.buffer])
      }
      void start().catch(fail)
    })
  } finally { busy = false }
}
