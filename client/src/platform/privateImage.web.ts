import type { ImageBytes } from '../api/transport/http'

export function imageSource({ mime, data }: ImageBytes, signal: AbortSignal) {
  if (signal.aborted) return ''
  const uri = URL.createObjectURL(new Blob([data], { type: mime }))
  signal.addEventListener('abort', () => URL.revokeObjectURL(uri), { once: true })
  return uri
}
