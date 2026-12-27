import assert from 'node:assert/strict'
import test from 'node:test'
import { ApiError } from '../src/api/transport/http.ts'
import { pushRegistration } from '../src/sync/pushRegistration.ts'

const token = 'ab'.repeat(32)
const hidden = { token, preview: { version: 1, mode: 'hidden' } }
const full = (key: string) => ({ token, preview: { version: 1, mode: 'full', public_key: key } })

test('unchanged token registers again when the key rotates, previews change or iOS access returns', async () => {
  const calls: unknown[] = []
  const device = pushRegistration(async body => { calls.push(body) }, async () => { calls.push('DELETE') })
  assert.equal(await device.register(token, 'first'), true)
  await device.register(token, 'first')
  await device.register(token, 'first', true)
  await device.register(token, 'rotated')
  await device.register(token)
  await device.register(token)
  await device.unregister()
  await device.unregister()
  await device.register(token)
  const next = 'bc'.repeat(32)
  await device.register(next)
  await assert.rejects(device.register('invalid'), /invalid_token/)
  await assert.rejects(device.register(token + 'a'), /invalid_token/)
  assert.deepEqual(calls, [full('first'), full('first'), full('rotated'), hidden, 'DELETE', hidden, { ...hidden, token: next }])
})

test('old server receives token only, and the next sync retries v1 after upgrade', async () => {
  const calls: unknown[] = []
  const device = pushRegistration(async body => {
    calls.push(body)
    if (calls.length === 1) throw new ApiError(422, 'invalid_request')
  }, async () => {})
  assert.equal(await device.register(token, 'first'), false)
  assert.equal(await device.register(token, 'first'), true)
  assert.deepEqual(calls, [full('first'), { token }, full('first')])
})

test('an uncertain result never suppresses a retry or falls back to legacy registration', async () => {
  const calls: unknown[] = []
  let offline = false
  const device = pushRegistration(async body => {
    calls.push(body)
    if (offline) throw new ApiError(0, 'network_error')
  }, async () => {
    calls.push('DELETE')
    if (offline) throw new ApiError(0, 'network_error')
  })
  await device.register(token)
  offline = true
  await assert.rejects(device.register(token, 'first'), { code: 'network_error' })
  offline = false
  await device.register(token)
  offline = true
  await assert.rejects(device.unregister(), { code: 'network_error' })
  offline = false
  await device.unregister()
  assert.deepEqual(calls, [hidden, full('first'), hidden, 'DELETE', 'DELETE'])
})
