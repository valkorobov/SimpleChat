import { requireOptionalNativeModule } from 'expo'

type Native = {
  supports(duration: number): boolean
  recognize(id: number, audio: Uint8Array, duration: number): Promise<string>
  cancel(id: number): Promise<void>
}

const native = requireOptionalNativeModule<Native>('SimpleChatTinyASR')
let next = 0

export function supportsLocal(duration: number): boolean {
  return !!native && duration >= 1 && duration <= 300 && native.supports(duration)
}

export async function recognizeLocal(audio: ArrayBuffer, duration: number, signal: AbortSignal): Promise<string> {
  if (signal.aborted) throw new DOMException('Cancelled', 'AbortError')
  if (!native || !supportsLocal(duration) || audio.byteLength < 12 || audio.byteLength >= 4 * 1024 ** 2) {
    throw Error('Local transcription unavailable')
  }
  const id = ++next
  const stop = () => { void native.cancel(id).catch(() => {}) }
  signal.addEventListener('abort', stop, { once: true })
  try {
    const text = await native.recognize(id, new Uint8Array(audio), duration)
    if (signal.aborted) throw new DOMException('Cancelled', 'AbortError')
    return text
  } finally { signal.removeEventListener('abort', stop) }
}
