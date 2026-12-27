import type { components } from '../api/generated/schema'
import { ApiError } from '../api/transport/http.ts'

type Registration = components['schemas']['DeviceRegistration']

// Called serially by the notification provider. A changed preference or a
// rotated key needs another PUT even when APNs returns the same device token.
export function pushRegistration(put: (body: Registration) => Promise<void>, remove: () => Promise<void>) {
  let current: { token: string; publicKey?: string } | null | undefined

  async function register(token: string, publicKey?: string, force = false) {
    if (!/^(?:[0-9a-f]{2}){16,256}$/i.test(token)) throw new Error('invalid_token')
    if (!force && current?.token === token && current.publicKey === publicKey) return true
    // A timeout can mean the server applied the change but the reply was lost.
    current = undefined
    try {
      await put({ token, preview: publicKey
        ? { version: 1, mode: 'full', public_key: publicKey }
        : { version: 1, mode: 'hidden' } })
    } catch (error) {
      // Older servers reject unknown fields. Retry v1 on the next sync.
      if (!(error instanceof ApiError && error.status === 422 && error.code === 'invalid_request')) throw error
      await put({ token })
      return false
    }
    current = { token, publicKey }
    return true
  }

  async function unregister() {
    if (current === null) return
    current = undefined
    await remove()
    current = null
  }
  return { register, unregister }
}
