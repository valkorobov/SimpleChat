import { Passkey, type PasskeyCreateRequest, type PasskeyGetRequest } from 'react-native-passkey'
import { ApiError } from '../api/transport/http'

// Trusted devices require a non-synchronising authenticator. iCloud passkeys
// remain available for ordinary login. The API also verifies the backup flags.
export async function createKey(options: Record<string, unknown>, device = false): Promise<Record<string, unknown>> {
  if (!Passkey.isSupported()) throw new ApiError(0, 'webauthn_unavailable')
  const request = options as unknown as PasskeyCreateRequest
  const body: PasskeyCreateRequest = {
    ...request, authenticatorSelection: { ...request.authenticatorSelection, userVerification: 'required' },
  }
  const credential = device ? await Passkey.createSecurityKey(body) : await Passkey.create(body)
  return { ...credential, type: 'public-key' }
}

export async function getKey(options: Record<string, unknown>, device = false): Promise<Record<string, unknown>> {
  if (!Passkey.isSupported()) throw new ApiError(0, 'webauthn_unavailable')
  const request = options as unknown as PasskeyGetRequest
  const body: PasskeyGetRequest = { ...request, userVerification: 'required' }
  const credential = device ? await Passkey.getSecurityKey(body) : await Passkey.get(body)
  return { ...credential, type: 'public-key', rawId: credential.rawId ?? credential.id }
}
