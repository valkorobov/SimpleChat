import { test } from 'node:test'
import assert from 'node:assert/strict'
import { activityKind, activityRoute, restoreAdmission } from '../src/platform/callActivityPath.ts'
import { admissionGuard, admissionTokens } from '../src/features/groupCalls/admission.ts'

const binding = crypto.randomUUID()
const base = 'simplechat://call-activity/' + binding + '/'

test('activity links have one opaque binding and a navigation action, never call commands', () => {
  for (const [action, kind] of Object.entries({
    open: 'group', people: 'group', leave: 'group', personal: 'personal', admission: 'admission', withdraw: 'admission',
  })) {
    const route = activityRoute(base + action)
    assert.deepEqual(route, { binding, action })
    assert.equal(activityKind(route!), kind)
  }
  for (const bad of [base + 'end', base + 'approve', base + 'micOn', base + 'join', base + 'open?join=1',
    base + 'admission#token', base + 'open/leave', base + 'leave/', base + '%6fpen',
    base.replace('simplechat:', 'https:') + 'people', base.replace(binding, 'abc') + 'open']) {
    assert.equal(activityRoute(bad), undefined)
  }
})

test('cold launch resumes just the originating session, endpoint and unexpired seat', () => {
  const owner = { session: crypto.randomUUID(), origin: 'https://calls.test', account: crypto.randomUUID() }
  const pending = { ...owner, id: crypto.randomUUID(), binding, endpoint: crypto.randomUUID(),
    seat: crypto.randomUUID(), until: 150_000, version: 5 }
  const data = JSON.stringify(pending)
  assert.deepEqual(restoreAdmission(data, owner, binding, 149_999), pending)
  assert.equal(restoreAdmission(data, owner, binding, 150_000), undefined)
  assert.equal(restoreAdmission(data, owner, crypto.randomUUID(), 1), undefined)
  for (const key of ['origin', 'account', 'session', 'seat', 'endpoint', 'id', 'version', 'until']) {
    assert.equal(restoreAdmission(JSON.stringify({ ...pending, [key]: null }), owner, binding, 1), undefined)
  }
  for (const bad of [null, '{}', 'null', 'invalid']) assert.equal(restoreAdmission(bad, owner, binding, 1), undefined)
})

test('a background transition invalidates a ticket in flight and prevents automatic entry on resume', () => {
  const guard = admissionGuard(false)
  guard.request()
  assert.equal(guard.mayAutoJoin(), true)
  const first = guard.generation()
  assert.equal(guard.current(first, false), false)
  guard.interrupt()
  assert.equal(guard.current(first, true), false)
  assert.equal(guard.mayAutoJoin(), false)
  assert.equal(guard.current(guard.generation(), true), true)
  assert.equal(admissionGuard(true).mayAutoJoin(), false)
})

test('rotated credentials supersede a failed PUT and never reuse a version after a clock change', async () => {
  const prior = Date.now() + 10_000
  const stop = new AbortController()
  const pending = Promise.withResolvers<void>()
  const requests: [string, number][] = []
  const register = admissionTokens(prior, stop.signal, async (token, version) => {
    requests.push([token, version])
    if (token === 'old') await pending.promise
  })
  const first = register('old')
  await register('temporary')
  await register('latest')
  pending.reject(new Error('timeout'))
  await first
  await register('latest')
  stop.abort()
  await register('too late')
  assert.deepEqual(requests, [['old', prior + 1], ['latest', prior + 2]])
})

test('failed registration retries only on a fresh signal from the client', async () => {
  let attempts = 0
  const register = admissionTokens(0, new AbortController().signal, async () => {
    if (++attempts === 1) throw new Error('offline')
  })
  await register('same')
  assert.equal(attempts, 1)
  await register('same')
  await register('same')
  assert.equal(attempts, 2)
})
