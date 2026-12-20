export type Method = 'code' | 'device' | 'contacts'
export type Purpose = 'full' | 'totp'
export type Pending = {
  request_id: string
  method: Method
  purpose: Purpose
  phrase: string
  expires_at: string
}
export type Step = 'status' | 'claim' | 'finish' | 'cancel'

export function encode(bytes: Uint8Array) {
  return btoa(String.fromCharCode(...bytes)).replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '')
}

export async function envelope(id: string, action: Step, body: object, sign: (input: Uint8Array) => Promise<Uint8Array>) {
  const payload = JSON.stringify(body)
  const bytes = new TextEncoder().encode(['simplechat-recovery-v1', id, action, payload].join('\n'))
  return { payload, signature: encode(await sign(bytes)) }
}
