import assert from 'node:assert/strict'
import { test } from 'node:test'
import type { InviteAccess, InviteGrant } from '../src/api/serviceInvites'
import { expiryDelay, inviteNumber, previewInvite, quotaFloor, uncertainIssue } from '../src/sync/serviceInvites.ts'

const delegate: InviteAccess = {
  role: 'delegate', issuance_enabled: true, policy_version: 3, quota: 5, used: 2, reserved: 1, available: 2, next_expiry: null,
}
const admin: InviteAccess = { ...delegate, role: 'admin', quota: null, used: 0, reserved: 0, available: null }

test('a guest place and a lifetime must be finite whole decimal numbers', () => {
  for (const bad of ['', ' ', '-2', '1e2', '10.5', '+1', '0x10', '１', '0', '2147483648']) {
    assert.equal(inviteNumber(bad), null)
  }
  assert.equal(inviteNumber('0', 0), 0)
  assert.equal(inviteNumber(' 0005 '), 5)
  assert.deepEqual(previewInvite(admin, '2147483647', '365').body, { max_uses: 2147483647, ttl_days: 365 })
  for (const bad of ['0', '2.0', '365.1', '366']) assert.equal(previewInvite(admin, '1', bad).body, null)
})

test('the issue form reflects current delegate availability and blocks a newly paused or revoked grant', () => {
  assert.deepEqual(previewInvite(delegate, '2', '7'), {
    max_uses: 2, ttl_days: 7, remaining: 0, body: { max_uses: 2, ttl_days: 7 },
  })
  assert.equal(previewInvite(delegate, '3', '7').body, null)
  assert.equal(previewInvite({ ...delegate, available: null }, '1', '1').body, null)
  assert.equal(previewInvite({ ...delegate, role: 'none' }, '1', '1').body, null)
  for (const access of [admin, delegate]) {
    assert.equal(previewInvite({ ...access, issuance_enabled: false }, '1', '7').body, null)
  }
  assert.equal(previewInvite(admin, '1', '7').remaining, null)
})

test('grant edits retain spent places after revocation and include every active reservation', () => {
  const grant: InviteGrant = {
    account_id: 'a', username: 'test', enabled: true, quota: 5, used: 2, reserved: 1, available: 2, active_count: 1, version: 3,
  }
  assert.equal(quotaFloor(undefined), 0)
  assert.equal(inviteNumber('2', quotaFloor(grant)), null)
  assert.equal(inviteNumber('3', quotaFloor(grant)), 3)
  assert.equal(quotaFloor({ ...grant, enabled: false, reserved: 0, active_count: 0 }), 2)
})

test('network failures and duplicate request IDs require reconciling the exact issuance', () => {
  assert.equal(uncertainIssue(409, 'invite_request_repeated'), true)
  for (const status of [0, 408, 500, 502, 504]) assert.equal(uncertainIssue(status, 'http_error'), true)
  for (const status of [400, 403, 409, 422, 429]) assert.equal(uncertainIssue(status, 'invite_issuance_paused'), false)
})

test('expiry refresh covers short deadlines, skew and lifetimes beyond the timer range', () => {
  const now = Date.parse('2026-12-27T00:00:00Z')
  assert.equal(expiryDelay('2026-12-27T00:00:01Z', now), 1250)
  assert.equal(expiryDelay('2026-12-26T00:00:00Z', now), 5000)
  assert.ok(expiryDelay('2027-12-27T00:00:00Z', now) < 2 ** 31)
})
