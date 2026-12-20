import assert from 'node:assert/strict'
import { randomBytes } from 'node:crypto'
import { test } from 'node:test'
import { ed25519 } from '@noble/curves/ed25519.js'
import { encode, envelope } from '../src/features/recovery/protocol.ts'

test('iOS and Web recovery signatures use the server envelope and unpadded base64url', async () => {
  const seed = randomBytes(32)
  const publicKey = ed25519.getPublicKey(seed)
  assert.equal(encode(publicKey), Buffer.from(publicKey).toString('base64url'))
  const key = await crypto.subtle.importKey('raw', new Uint8Array(publicKey), 'Ed25519', false, ['verify'])
  const id = '0f67cf84-8125-487d-b719-1f5761606349'
  const body = { password: 'пароль с пробелами', saved: true }
  const signed = await envelope(id, 'finish', body, async bytes => ed25519.sign(bytes, seed))
  assert.equal(signed.payload, JSON.stringify(body))
  assert.match(signed.signature, /^[a-zA-Z0-9_-]{86}$/)
  const message = Buffer.from('simplechat-recovery-v1\n' + id + '\nfinish\n' + signed.payload)
  assert.equal(await crypto.subtle.verify('Ed25519', key, Buffer.from(signed.signature, 'base64url'), message), true)
})
