import Constants from 'expo-constants'
import { Passkey, type PasskeyCreateRequest, type PasskeyGetRequest } from 'react-native-passkey'
import { ApiError } from '../api/transport/http'
import { server } from './credentials'
import { iosOrigin } from './origin'
import { nativePasskeyFailure, passkeyServerIssue } from './passkeyStatus'

// An existing development build can receive JS updates before it is rebuilt
// with the new manifest. Use its configured API origin in that case.
const origin = iosOrigin(Constants.expoConfig?.extra?.passkeyOrigin ?? process.env.EXPO_PUBLIC_API_URL, __DEV__)
export function getPasskeyNotice() {
  return passkeyServerIssue(server.current(), origin)
}

async function perform<T>(rpId: string | undefined, request: () => Promise<T>) {
  // The native provider expects a non-null RP ID. Never derive it from a
  // challenge or replace it with a different host to make registration work.
  const issue = getPasskeyNotice()
  if (issue) throw new ApiError(0, issue)
  if (!rpId || !origin || new URL(origin).hostname !== rpId) throw new ApiError(0, 'passkey_domain')
  if (!Passkey.isSupported()) throw new ApiError(0, 'passkey_provider')
  try { return await request() }
  catch (reason) { throw new ApiError(0, nativePasskeyFailure(reason)) }
}

// Trusted devices require a non-synchronising authenticator. iCloud passkeys
// remain available for ordinary login. The API also verifies the backup flags.
export async function createKey(options: Record<string, unknown>, device = false): Promise<Record<string, unknown>> {
  const request = options as unknown as PasskeyCreateRequest
  const body: PasskeyCreateRequest = {
    ...request, authenticatorSelection: { ...request.authenticatorSelection, userVerification: 'required' },
  }
  const credential = await perform(request.rp?.id,
    () => device ? Passkey.createSecurityKey(body) : Passkey.create(body))
  return { ...credential, type: 'public-key' }
}

export async function getKey(options: Record<string, unknown>, device = false): Promise<Record<string, unknown>> {
  const request = options as unknown as PasskeyGetRequest
  const body: PasskeyGetRequest = { ...request, userVerification: 'required' }
  const credential = await perform(request.rpId, () => device ? Passkey.getSecurityKey(body) : Passkey.get(body))
  return { ...credential, type: 'public-key', rawId: credential.rawId ?? credential.id }
}
