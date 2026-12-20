import { createKey, getKey } from '../platform/passkeys'
import { api, ApiError } from './transport'
import type { components } from './generated/schema'

type Schema = components['schemas']
export type Proof = Schema['Proof']
export type Options = Schema['Options']
export type FactorKey = Schema['KeyInfo']
export type Factors = Schema['simplechat__identity__application__use_cases__factors__Status']
export type FactorAction = 'totp_start' | 'totp_remove' | 'key_start' | 'device_start' | 'key_remove' |
  'key_rename' | 'password_disable' | 'password_enable' | 'password_change'
type Change = Schema['Change'] & { action: FactorAction | 'totp_finish' | 'key_finish' | 'device_finish' |
  'approval_enable' | 'approval_disable' | 'emergency' }

export function listFactors(sessionId: string, signal?: AbortSignal) {
  return api.request<Factors>('/factors', { sessionId, signal })
}

async function assertKey({ challenge_id, options }: Options): Promise<Proof> {
  const credential = await getKey(options)
  return { challenge_id, credential }
}

export async function passkeyLogin() {
  const options = await api.anonymous<Options>('/passkeys/options', { method: 'POST' })
  return api.authenticate('/passkeys/login', await assertKey(options))
}

export async function verifyKey(sessionId: string, action: string, target?: string): Promise<Proof> {
  const options = await api.request<Options>('/factors/options', {
    sessionId, activity: true, method: 'POST', body: { action, target },
  })
  return assertKey(options)
}

export function changeFactors(sessionId: string, body: Change) {
  return api.updateSession<Schema['Changed']>('/factors/change', sessionId, body)
}

export async function registerKey(sessionId: string, challenge: Options, name: string, device: boolean) {
  const { challenge_id, options } = challenge
  const credential = await createKey(options, device)
  if (!credential.id) throw new ApiError(0, 'invalid_passkey')
  return changeFactors(sessionId, {
    action: device ? 'device_finish' : 'key_finish', name, proof: { challenge_id, credential },
  })
}
