import type { InviteAccess, InviteGrant } from '../api/serviceInvites'

export function inviteNumber(text: string, min = 1, max = 2_147_483_647) {
  const clean = text.trim()
  const value = Number(clean)
  return /^[0-9]+$/.test(clean) && value >= min && value <= max ? value : null
}

export function previewInvite(access: InviteAccess, count: string, days: string) {
  const max_uses = inviteNumber(count)
  const ttl_days = inviteNumber(days, 1, 365)
  const remaining = access.available === null || max_uses === null ? null : access.available - max_uses
  const allowed = access.issuance_enabled && (access.role === 'admin' ||
    (access.role === 'delegate' && remaining !== null && remaining >= 0))
  return { max_uses, ttl_days, remaining, body: max_uses && ttl_days && allowed ? { max_uses, ttl_days } : null }
}

export function quotaFloor(grant?: InviteGrant) {
  return grant ? grant.used + grant.reserved : 0
}

export function expiryDelay(expiry: string, now: number) {
  const delay = Date.parse(expiry) - now + 250
  // A slow device clock or an already due deadline must not induce a tight
  // refresh loop. Long lifetimes exceed the signed 32-bit timer range.
  return delay > 0 ? Math.min(2_000_000_000, delay) : 5000
}

// In addition to timeouts, an intermediary can return an error after the
// transaction committed. Never create a replacement on the user's behalf.
export function uncertainIssue(status: number, code: string) {
  return status === 0 || status === 408 || status >= 500 || code === 'invite_request_repeated'
}
