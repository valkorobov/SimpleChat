import assert from 'node:assert/strict'
import test from 'node:test'
import { Transport } from '../src/api/transport/http.ts'
import { nativeSession } from '../src/platform/nativeSession.ts'

const original = 'https://one.test'
const custom = 'https://two.test:9443'
const login = { login: 'user', password: 'a-test-passphrase' }
const grant = {
  session_id: 'device-A', access_token: 'access-A', refresh_token: 'refresh-A',
  profile: { account_id: 'alice', username: 'alice', display_name: 'Алиса' },
}

function keychain(record?: object) {
  let value = record ? JSON.stringify(record) : null
  return {
    load: async () => value,
    save: async (data: string) => { value = data },
    start(initial?: string) {
      const { credentials, server } = nativeSession(initial, this)
      return { server, api: new Transport(credentials, () => 'rotation') }
    },
  }
}

test('selected origin survives relaunch, token rotation and logout, including sockets and media', async t => {
  const store = keychain()
  const first = store.start()
  const requests: Request[] = []
  t.mock.method(globalThis, 'fetch', (input: string, init: RequestInit) => {
    requests.push(new Request(input, init))
    return init.method === 'DELETE' ? new Response(null, { status: 204 }) : Response.json(grant)
  })
  assert.equal(await first.api.restore(), null)
  await assert.rejects(first.api.login(login), { code: 'api_url_missing' })
  await assert.rejects(first.server.select(custom + '/v1'), { code: 'api_url_missing' })
  assert.equal(requests.length, 0)
  assert.equal(await first.server.select(' ' + custom + '/ '), custom)
  const signingIn = first.api.login(login)
  await assert.rejects(first.server.select(original), { code: 'session_changed' })
  await signingIn
  await assert.rejects(first.api.forgetUnrestoredSession(), { code: 'session_changed' })

  const next = store.start(original)
  await next.api.restore()
  assert.equal(next.server.current(), custom)
  assert.equal(requests[1].url, custom + '/v1/sessions/refresh')
  assert.equal((await requests[1].json()).refresh_token, grant.refresh_token)
  assert.equal(next.api.mediaSource(grant.session_id, 'mid').uri, custom + '/v1/messages/mid/attachment?variant=content')
  t.mock.method(globalThis, 'WebSocket', class {
    url: string
    constructor(url: string) { this.url = url }
  })
  assert.equal(next.api.openSocket().url, 'wss://two.test:9443/v1/events?presence=1&calls=1&video=1&typing=1&rooms=1')
  await next.api.logout()
  assert.ok(requests.every(req => new URL(req.url).origin === custom))
  assert.deepEqual(JSON.parse((await store.load())!), { origin: custom })
  const signedOut = store.start(original)
  assert.equal(await signedOut.api.restore(), null)
  assert.equal(signedOut.server.current(), custom)
  await signedOut.server.select(original)
  await signedOut.api.login(login)
  const last = requests.at(-1)!
  assert.equal(last.url, original + '/v1/sessions')
  assert.equal(last.headers.has('Authorization'), false)
  assert.deepEqual(await last.json(), login)
})

test('a concurrent switch cancels a login submitted for the previous address', async t => {
  const { api, server } = keychain().start(original)
  await api.restore()
  const fetch = t.mock.method(globalThis, 'fetch', () => Response.json(grant))
  const switching = server.select(custom)
  await assert.rejects(api.login(login), { code: 'session_changed' })
  assert.equal(await switching, custom)
  assert.equal(fetch.mock.callCount(), 0)
})

test('an unreachable server cannot forward a refresh token to a replacement', async t => {
  const store = keychain({ origin: custom, session_id: 'A', refresh_token: 'secret' })
  const { api, server } = store.start(original)
  const urls: string[] = []
  t.mock.method(globalThis, 'fetch', (input: string) => { urls.push(input); throw new Error('offline') })
  await assert.rejects(api.restore(), { code: 'network_error' })
  await assert.rejects(server.select(original), { code: 'session_changed' })
  await api.forgetUnrestoredSession()
  await server.select(original)
  assert.equal(await api.restore(), null)
  assert.deepEqual(urls, [custom + '/v1/sessions/refresh', custom + '/v1/sessions/refresh'])
  assert.deepEqual(JSON.parse((await store.load())!), { origin: original })
})

test('legacy tokens only migrate to the original build default, invalid bindings never fall back', async t => {
  const old = { session_id: 'A', refresh_token: 'secret' }
  const store = keychain(old)
  const urls: string[] = []
  t.mock.method(globalThis, 'fetch', (url: string) => { urls.push(url); return Response.json(grant) })
  await store.start(original).api.restore()
  assert.equal(JSON.parse((await store.load())!).origin, original)
  for (const app of [keychain(old).start(), keychain({ ...old, origin: 'http://invalid' }).start(original)]) {
    assert.equal(await app.api.restore(), null)
    assert.equal(app.server.current(), undefined)
    await app.server.select(custom)
    assert.equal(await app.api.restore(), null)
  }
  assert.deepEqual(urls, [original + '/v1/sessions/refresh'])
})

test('a failed Keychain write leaves the previous address intact', async () => {
  const store = keychain()
  store.save = async () => { throw new Error() }
  const { server } = store.start(original)
  await assert.rejects(server.select(custom), { code: 'secure_storage_failed' })
  assert.equal(server.current(), original)
})

test('only clearing the saved session removes the preview key, with a retry after cold start', async () => {
  const session = { session_id: 'device-A', refresh_token: 'refresh-A' }
  const store = keychain({ ...session, origin: original })
  let attempts = 0
  const { credentials } = nativeSession(original, {
    ...store,
    clearPreviews() {
      attempts++
      if (attempts === 1) throw new Error('shared group unavailable')
    },
  })
  await credentials.read()
  await credentials.write({ ...session, refresh_token: 'rotated' })
  assert.equal(attempts, 0)
  await credentials.write(null)
  assert.equal(attempts, 1)
  assert.deepEqual(JSON.parse((await store.load())!), { origin: original })
  const cold = nativeSession(original, { ...store, clearPreviews() { attempts++ } })
  assert.deepEqual(await cold.credentials.read(), {})
  assert.equal(attempts, 2)
})

test('forgetting an unreachable server must clear previews before losing the session', async () => {
  const record = { session_id: 'device-A', refresh_token: 'refresh-A', origin: custom }
  const store = keychain(record)
  let locked = true
  const actions: string[] = []
  const { credentials } = nativeSession(custom, {
    load: store.load,
    save: async value => { actions.push('session'); await store.save(value) },
    clearPreviews() {
      actions.push('previews')
      if (locked) throw new Error('locked')
    },
  })
  const api = new Transport(credentials, () => 'rotation')
  await assert.rejects(api.forgetUnrestoredSession(), { code: 'secure_storage_failed' })
  assert.deepEqual(JSON.parse((await store.load())!), record)
  locked = false
  await api.forgetUnrestoredSession()
  assert.deepEqual(actions, ['previews', 'previews', 'session'])
  assert.deepEqual(JSON.parse((await store.load())!), { origin: custom })
})

test('a legacy login gains its cache owner only after refresh, token rotation retains it and logout purges it', async t => {
  const store = keychain({ origin: custom, session_id: grant.session_id, refresh_token: grant.refresh_token })
  const owners: unknown[] = []
  const { credentials } = nativeSession(original, {
    ...store, bindCache: async owner => { owners.push(owner) },
  })
  const api = new Transport(credentials, () => 'rotation')
  t.mock.method(globalThis, 'fetch', (input: string, init: RequestInit) => {
    if (init.method === 'DELETE') return new Response(null, { status: 204 })
    if (input.endsWith('/sessions/current')) return Response.json({ code: 'invalid_session' }, { status: 401 })
    return Response.json(grant)
  })
  await credentials.read()
  assert.deepEqual(owners, [null])
  await api.restore()
  assert.equal((await credentials.read()).account_id, 'alice')
  const owner = { accountId: 'alice', sessionId: 'device-A', origin: custom }
  assert.deepEqual(owners.at(-1), owner)
  owners.length = 0
  await api.restore()
  assert.ok(owners.length)
  for (const binding of owners) assert.deepEqual(binding, owner)
  await api.logout()
  assert.equal(owners.at(-1), null)
})

test('forget and refused recovery clear a cold cache before any private screen mounts', async t => {
  for (const reset of ['forget', 'revoked', 'different account']) {
    const store = keychain({ origin: original, session_id: grant.session_id, refresh_token: grant.refresh_token,
      account_id: grant.profile.account_id })
    const purges: string[] = []
    const { credentials } = nativeSession(original, {
      ...store,
      bindCache: async owner => { if (!owner) purges.push('cache') },
      clearPreviews: () => purges.push('push'),
    })
    const api = new Transport(credentials, () => 'rotation')
    t.mock.method(globalThis, 'fetch', () => reset === 'revoked'
      ? Response.json({ code: 'invalid_session' }, { status: 401 })
      : Response.json({ ...grant, profile: { ...grant.profile, account_id: 'bob' } }))
    if (reset === 'forget') {
      await credentials.read()
      await api.forgetUnrestoredSession()
    } else assert.equal(await api.restore(), null)
    assert.equal(api.current(), null)
    assert.deepEqual(purges, ['cache', 'push'])
    assert.deepEqual(JSON.parse((await store.load())!), { origin: original })
    t.mock.restoreAll()
  }
})
