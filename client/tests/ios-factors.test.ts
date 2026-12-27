import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import test from 'node:test'
import { factorRecheck } from '../src/features/factors/recheck.ts'
import { nativePasskeyFailure, passkeyServerIssue, passkeySiteIssue } from '../src/platform/passkeyStatus.ts'

test('new-session restrictions are checked against the server even when the local clock is ahead', () => {
  const until = '2026-01-03T00:00:00Z'
  const end = Date.parse(until)
  assert.equal(factorRecheck(null), false)
  assert.equal(factorRecheck(until, end - 86_400_000), 30_000)
  assert.equal(factorRecheck(until, end - 2_000), 2_100)
  assert.equal(factorRecheck(until, end), 5_000)
  assert.equal(factorRecheck(until, end + 5_000), 5_000)
})

test('iOS separates site setup from native credential, cancellation and timeout errors', () => {
  assert.equal(passkeySiteIssue('https://localhost:8443'), 'passkey_local')
  assert.equal(passkeySiteIssue('https://127.0.0.1'), 'passkey_local')
  assert.equal(passkeySiteIssue('https://chat.test:8443'), 'passkey_origin')
  assert.equal(passkeySiteIssue('https://chat.test:443'), undefined)
  assert.equal(nativePasskeyFailure({ error: 'BadConfiguration' }), 'passkey_domain')
  assert.equal(nativePasskeyFailure({ error: 'RequestFailed' }, 'passkey_local'), 'passkey_local')
  assert.equal(nativePasskeyFailure({ error: 'UserCancelled' }, 'passkey_local'), 'webauthn_cancelled')
  assert.equal(nativePasskeyFailure({ error: 'NoCredentials' }), 'passkey_missing')
  assert.equal(nativePasskeyFailure({ error: 'TimedOut' }), 'passkey_timeout')
  assert.equal(nativePasskeyFailure({ error: 'CredentialAlreadyExists' }), 'key_registered')
  assert.equal(nativePasskeyFailure({ message: 'do not expose this' }), 'passkey_failed')
})

test('choosing a server cannot grant it the build’s associated domain', () => {
  const associated = 'https://chat.test'
  assert.equal(passkeyServerIssue('https://[::1]', associated), 'passkey_local')
  assert.equal(passkeyServerIssue('https://chat.test:9443', associated), 'passkey_origin')
  assert.equal(passkeyServerIssue('https://other.test', associated), 'passkey_domain')
  assert.equal(passkeyServerIssue(associated, undefined), 'passkey_domain')
  assert.equal(passkeyServerIssue(associated, associated), undefined)
})

test('the private AASA development mode is explicit and stays out of normal and production builds', () => {
  const configure = createRequire(import.meta.url)('../app.config.js')
  const env = process.env
  const config = { ios: { bundleIdentifier: 'dev.simplechat.mobile' }, plugins: [] }
  try {
    process.env = { NODE_ENV: 'test', SIMPLECHAT_WEB_ORIGIN: 'https://chat.test' }
    const normal = configure({ config })
    assert.deepEqual(normal.ios.associatedDomains, ['webcredentials:chat.test', 'applinks:chat.test'])
    assert.equal(normal.extra.passkeyOrigin, 'https://chat.test')
    process.env.SIMPLECHAT_IOS_ASSOCIATED_DOMAINS_MODE = 'developer'
    assert.deepEqual(configure({ config }).ios.associatedDomains,
      ['webcredentials:chat.test?mode=developer', 'applinks:chat.test?mode=developer'])
    process.env.SIMPLECHAT_APNS_ENVIRONMENT = 'production'
    assert.throws(() => configure({ config }))
    delete process.env.SIMPLECHAT_APNS_ENVIRONMENT
    process.env.SIMPLECHAT_WEB_ORIGIN = 'https://localhost:8443'
    assert.throws(() => configure({ config }))
  } finally { process.env = env }
})
