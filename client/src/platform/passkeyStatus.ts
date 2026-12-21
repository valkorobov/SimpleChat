// Native WebAuthn uses the RP domain. A local API URL alone does not establish
// an Apple webcredentials association or carry an alternate port to iOS.
export function passkeySiteIssue(origin?: string) {
  if (!origin) return
  const url = new URL(origin)
  if (url.hostname === 'localhost' || /^[.0-9]+$/.test(url.hostname) || url.hostname.startsWith('[')) return 'passkey_local'
  if (url.protocol !== 'https:' || url.port) return 'passkey_origin'
}

// Changing the API address cannot add an associated domain to the signed app.
export function passkeyServerIssue(selected?: string, associated?: string) {
  return passkeySiteIssue(selected) ?? (!associated || selected !== associated ? 'passkey_domain' : undefined)
}

// react-native-passkey exposes structured error names. Never display the
// underlying native message, which can include user or registration data.
export function nativePasskeyFailure(reason: unknown, siteIssue?: string) {
  const code = reason && typeof reason === 'object' && 'error' in reason ? reason.error : undefined
  switch (code) {
    case 'UserCancelled':
    case 'Aborted': return 'webauthn_cancelled'
    case 'TimedOut': return 'passkey_timeout'
    case 'InvalidChallenge': return 'invalid_challenge'
    case 'CredentialAlreadyExists': return 'key_registered'
    case 'NoCredentials': return 'passkey_missing'
    case 'NotSupported':
    case 'NoCreateOption': return 'passkey_provider'
    case 'BadConfiguration': return siteIssue ?? 'passkey_domain'
    default: return siteIssue ?? 'passkey_failed'
  }
}
