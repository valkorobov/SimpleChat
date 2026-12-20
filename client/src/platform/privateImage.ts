import { fromByteArray } from 'base64-js'
import type { ImageBytes } from '../api/transport/http'

// The native Image loader cannot reliably resolve blob: URLs. Encode directly
// from the authenticated response without a second copy in the RN Blob store.
export function imageSource({ mime, data }: ImageBytes, signal: AbortSignal) {
  if (signal.aborted) return ''
  return 'data:' + mime + ';base64,' + fromByteArray(new Uint8Array(data))
}
