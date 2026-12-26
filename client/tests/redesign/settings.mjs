// Isolated UI states, reset between XCTest scenarios. No real credentials or signing material.
export function settingsFixture({ session, event, id, iso }) {
  const ok = [null, 204]
  const password = 'local-qa-test-only'
  const other = id(501)
  const started = iso(Date.now() - 3 * 86400000)
  let restricted = null, totp = false, codes = false, second = true, review = null
  let hold = false, release

  return (method, path, body) => {
    if (method === 'POST' && path.startsWith('/fixture/settings-')) {
      release?.()
      release = undefined
      hold = path.endsWith('hold')
      restricted = path.endsWith('lock') ? iso(Date.now() + 3600000) : null
      totp = false
      codes = false
      second = true
      review = null
      return ok
    }
    if (method === 'POST' && path === '/registrations') {
      if (body.password !== password) return [{ code: 'invalid_password' }, 400]
      return body.code === 'example' ? [session] : [{ code: 'invalid_invite' }, 400]
    }
    if (method === 'POST' && path === '/sessions' && body.login === 'UserTOTP' && body.password === password) {
      if (body.totp === '123456') return [session]
      return [{ code: body.totp ? 'invalid_totp' : 'totp_required' }, 401]
    }
    if (path === '/sessions' && method === 'GET') {
      const current = { session_id: session.session_id, client: 'ios', os: 'iOS', version: '1.0', is_current: true,
        device_name: 'iPhone', created_at: event.created_at, last_user_activity_at: iso(Date.now()), restricted_until: restricted }
      const browser = { ...current, session_id: other, client: 'web', is_current: false, device_name: 'Safari',
        // Simulate network details still present in the cache after a restriction arrives.
        os: 'macOS', created_at: started, restricted_until: null, ip: '2001:db8:1234:abcd:9876:fedc:face:5678', region: null }
      return [{ server_time: iso(Date.now()), items: second ? [current, browser] : [current] }]
    }
    if (path === '/sessions/' + other && method === 'DELETE' && !restricted) {
      second = false
      return ok
    }
    if (path === '/security/events/1') return [{ ...event, session_id: session.session_id, device_name: 'iPhone',
      important: true, os: 'iOS', version: '1.0', ip: '192.0.2.5', region: null }]
    if (path === '/factors') return [{ keys: [], password_enabled: true, totp_enabled: totp,
      restricted_until: restricted, codes_ready: codes }]
    if (path === '/factors/change') {
      if (restricted) return [{ code: 'session_restricted' }, 403]
      if (body.action === 'totp_finish') {
        if (body.proof?.challenge_id !== id(502) || body.proof?.totp !== '123456') return [{ code: 'invalid_totp' }, 400]
        totp = true
        return [{}]
      }
      if (body.proof?.password !== password) return [{ code: 'invalid_credentials' }, 400]
      if (body.action === 'totp_start') return [{ challenge_id: id(502), secret: 'EXAMPLE2EXAMPLE3EXAMPLE4EXAMPLE5' }]
      if (body.action === 'emergency') {
        second = false
        review = { id: body.target, done: [] }
        return [{}]
      }
    }
    if (path === '/recovery/codes' && body.proof?.password === password) {
      const batch = [{ batch_id: id(503), codes: Array.from({ length: 10 }, (_, n) => 'example-code-' + n) }]
      return hold ? new Promise(resolve => { release = () => resolve(batch) }) : batch
    }
    if (path === '/recovery/codes/confirm' && body.batch_id === id(503)) {
      codes = true
      return ok
    }
    if (path === '/recovery' && codes)
      return [{ contacts: [], trusted_for: [], requests: [], votes: [], remaining: 10, issued_at: iso(Date.now()) }]
    if (path === '/approvals/review') {
      if (method === 'GET') return [review]
      if (method === 'PUT' && body.id === review?.id) {
        review = body.finish ? null : { id: review.id, done: body.done }
        return ok
      }
    }
  }
}
