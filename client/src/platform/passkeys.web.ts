import { ApiError } from '../api/transport/http'

export function getPasskeyNotice() { return undefined }

function available() {
  if (!window.isSecureContext || typeof PublicKeyCredential === 'undefined' ||
      typeof PublicKeyCredential.parseCreationOptionsFromJSON !== 'function' ||
      typeof PublicKeyCredential.parseRequestOptionsFromJSON !== 'function' ||
      typeof PublicKeyCredential.prototype.toJSON !== 'function') {
    throw new ApiError(0, 'webauthn_unavailable')
  }
}

function serialize(credential: Credential | null): Record<string, unknown> {
  if (!(credential instanceof PublicKeyCredential)) throw new ApiError(0, 'webauthn_cancelled')
  return { ...credential.toJSON() }
}

export async function createKey(options: Record<string, unknown>, device = false): Promise<Record<string, unknown>> {
  available()
  const publicKey = PublicKeyCredential.parseCreationOptionsFromJSON(
    options as unknown as PublicKeyCredentialCreationOptionsJSON)
  publicKey.authenticatorSelection = {
    ...publicKey.authenticatorSelection, userVerification: 'required',
    ...(device ? { authenticatorAttachment: 'cross-platform' as const } : {}),
  }
  return serialize(await navigator.credentials.create({ publicKey }))
}

export async function getKey(options: Record<string, unknown>, _device = false): Promise<Record<string, unknown>> {
  available()
  const publicKey = PublicKeyCredential.parseRequestOptionsFromJSON(
    options as unknown as PublicKeyCredentialRequestOptionsJSON)
  publicKey.userVerification = 'required'
  return serialize(await navigator.credentials.get({ publicKey }))
}
