import assert from 'node:assert/strict';
import { resolveObjectURL } from 'node:buffer';
import { test, type TestContext } from 'node:test';
import { Transport, type Credentials, type ImageBytes, type StoredSession } from '../src/api/transport/http.ts';
import { imageSource } from '../src/platform/privateImage.ts';
import { imageSource as webImage } from '../src/platform/privateImage.web.ts';
import { connect, decodeEvent, type Change } from '../src/api/transport/events.ts';

const session = {
  session_id: 'device-A',
  profile: { account_id: 'alice', username: 'alica', display_name: 'Алиса' },
};
const grant = { ...session, access_token: 'access-1', refresh_token: 'refresh-1' };
const login = { login: 'alice', password: 'a-test-passphrase' };
const denied = () => Response.json({ code: 'invalid_session' }, { status: 401 });
const owner = {
  ...session.profile, username: 'alice', display_name: 'Аля', bio: 'Читаю',
  can_edit_profile: true, can_change_username: true,
  username_change_available_at: null, profile_version: 12,
};

function environment(
  t: TestContext,
  client: Credentials['client'],
  handler: (path: string, request: Request) => Response | Promise<Response>,
) {
  let stored: StoredSession = {};
  let lock = Promise.resolve();
  const storage: Credentials = {
    client, origin: () => 'https://chat.test',
    deviceHeaders: client === 'ios' ? {
      'X-Device-Name': 'iPhone', 'X-Device-OS': 'iOS 27', 'X-App-Version': '0.1.0',
    } : undefined,
    read: async () => stored,
    write: async value => { stored = value ?? {}; },
    exclusive(action) {
      const result = lock.then(action);
      lock = result.then(() => undefined, () => undefined);
      return result;
    },
  };
  const requests: Request[] = [];
  t.mock.method(globalThis, 'fetch', (input: string, options: RequestInit) => {
    const req = new Request(input, options);
    requests.push(req);
    return handler(new URL(req.url).pathname, req);
  });
  const create = () => new Transport(storage, () => crypto.randomUUID());
  return { api: create(), create, storage, requests };
}

test('rate limiting preserves Retry-After on both passive reads and active requests', async t => {
  const { api } = environment(t, 'web', (path, req) => {
    if (path === '/v1/sessions') return Response.json(session)
    return Response.json({ code: 'rate_limited' }, {
      status: 429, headers: { 'Retry-After': req.method === 'POST' ? '12' : '5' },
    })
  })
  await api.login(login)
  for (const method of ['GET', 'POST'] as const) {
    await assert.rejects(api.request('/messages/1/transcription', { sessionId: session.session_id, method }),
      { code: 'rate_limited', status: 429, retryAfterMs: method === 'POST' ? 12000 : 5000 })
  }
})

test('only newer owner profiles for this session replace its public fields, even across token rotation', async t => {
  const { api, storage } = environment(t, 'ios', (path, req) => {
    if (path === '/v1/sessions') return Response.json(grant);
    if (path === '/v1/sessions/current') return denied();
    if (path === '/v1/sessions/refresh') {
      return Response.json({ ...grant, access_token: 'access-2', refresh_token: 'refresh-2' });
    }
    return Response.json(req.headers.get('Authorization'));
  });
  await api.login(login);
  const updated = { ...session, profile: { account_id: 'alice', username: 'alice', display_name: 'Аля' } };
  const changes: unknown[] = [];
  api.subscribe(current => changes.push(current));
  assert.ok(api.applyProfile(session.session_id, owner));
  assert.ok(!api.applyProfile(session.session_id, { ...owner, username: 'oldname', profile_version: 11 }));
  assert.throws(() => api.applyProfile('other-session', owner), { code: 'session_changed' });
  assert.throws(() => api.applyProfile(session.session_id, { ...owner, account_id: 'bob' }), { code: 'session_changed' });
  assert.deepEqual(await api.restore(), updated);
  assert.deepEqual(api.current(), updated);
  assert.deepEqual(changes, [updated]);
  assert.deepEqual(await storage.read(), { session_id: 'device-A', account_id: 'alice', refresh_token: 'refresh-2' });
  assert.equal(await api.request('/chats'), 'Bearer access-2');
});

test('after a web account switch the new profile starts with its own version and ignores old writes', async t => {
  const other = { session_id: 'device-B', profile: { ...session.profile, account_id: 'bob' } };
  const { api } = environment(t, 'web', path => Response.json(path === '/v1/sessions' ? session : other));
  await api.login(login);
  api.applyProfile(session.session_id, owner);
  assert.deepEqual(await api.restore(), other);
  assert.throws(() => api.applyProfile(session.session_id, owner), { code: 'session_changed' });
  assert.ok(api.applyProfile(other.session_id, { ...owner, account_id: 'bob', username: 'boris', profile_version: 1 }));
  assert.equal(api.current()?.profile.username, 'boris');
});

test('profile conflicts carry the current owner or rename deadline without using the message conflict field', async t => {
  const available = '2027-01-03T08:30:00Z';
  const { api, requests } = environment(t, 'web', path => {
    if (path === '/v1/sessions') return Response.json(session);
    const body = requests.length === 2 ? { code: 'profile_conflict', profile: owner }
      : { code: 'username_cooldown', username_change_available_at: available };
    return Response.json(body, { status: 409 });
  });
  await api.login(login);
  const save = () => api.request('/me/profile', { method: 'PATCH', activity: true });
  await assert.rejects(save(), { status: 409, code: 'profile_conflict', profile: owner, current: undefined });
  await assert.rejects(save(), { status: 409, code: 'username_cooldown', usernameChangeAvailableAt: available });
  assert.equal(requests[1].headers.get('X-User-Activity'), '1');
  assert.equal(requests[1].headers.get('X-CSRF-Protection'), '1');
});

test('native login sends display hints only on creation, and revoked credentials do not survive restore', async t => {
  let live = true;
  const { api, storage, requests } = environment(t, 'ios', path => {
    if (path === '/v1/sessions' && live) return Response.json(grant);
    if (path === '/v1/sessions/others') return Response.json({ code: 'session_restricted' }, { status: 403 });
    return denied();
  });
  await api.login(login);
  assert.equal(requests[0].headers.get('X-Device-Name'), 'iPhone');
  assert.equal(requests[0].headers.get('X-Device-OS'), 'iOS 27');
  assert.equal(requests[0].headers.get('X-App-Version'), '0.1.0');
  await assert.rejects(api.request('/sessions/others', { method: 'DELETE' }), { code: 'session_restricted' });
  assert.deepEqual(api.current(), session);
  live = false;
  await assert.rejects(api.request('/security/events'), { status: 401 });
  assert.equal(api.current(), null);
  assert.deepEqual(await storage.read(), {});
  assert.equal(new URL(requests.at(-1)!.url).pathname, '/v1/sessions/refresh');
  for (const request of requests.slice(1)) {
    for (const header of ['X-Device-Name', 'X-Device-OS', 'X-App-Version']) {
      assert.equal(request.headers.has(header), false);
    }
  }
});

test('a cold denial hides local data before persistent credential cleanup, even if cleanup fails', async t => {
  const { api, storage } = environment(t, 'ios', () => denied());
  await storage.write({ account_id: 'alice', session_id: session.session_id, refresh_token: grant.refresh_token });
  const order: string[] = [];
  api.subscribe(current => { if (!current) order.push('hidden'); });
  storage.write = async value => {
    if (!value) {
      order.push('cleanup');
      throw new Error('device locked');
    }
  };
  await assert.rejects(api.restore(), /device locked/);
  assert.deepEqual(order, ['hidden', 'cleanup']);
  assert.equal(api.current(), null);
});

test('iOS rotates once for concurrent requests, reusing the operation after a lost response', async t => {
  const bodies: unknown[] = [];
  const { api, storage, requests } = environment(t, 'ios', async (path, req) => {
    if (path === '/v1/sessions') return Response.json(grant);
    if (path === '/v1/sessions/refresh') {
      bodies.push(await req.json());
      if (bodies.length === 1) throw new TypeError('connection lost');
      return Response.json({ ...grant, access_token: 'access-2', refresh_token: 'refresh-2' });
    }
    return req.headers.get('Authorization') === 'Bearer access-2' ? Response.json([]) : denied();
  });
  assert.deepEqual(await api.login(login), session);
  assert.deepEqual(await storage.read(), { session_id: 'device-A', account_id: 'alice', refresh_token: 'refresh-1' });
  assert.deepEqual(await Promise.all([api.request('/chats'), api.request('/chats')]), [[], []]);
  assert.equal(bodies.length, 2);
  assert.deepEqual(bodies[0], bodies[1]);
  assert.deepEqual(await storage.read(), { session_id: 'device-A', account_id: 'alice', refresh_token: 'refresh-2' });
  assert.ok(requests.every(req => req.credentials === 'omit'));
  assert.ok(requests.every(req => req.headers.get('X-SimpleChat-Client') === 'ios'));
});

test('pre-login challenges never open a session or exchange a refresh token', async t => {
  const { api, storage, requests } = environment(t, 'ios', (path, req) => {
    if (path === '/v1/passkeys/options') return Response.json({ challenge_id: 'temporary' });
    if (path === '/v1/sessions') return Response.json({ code: 'totp_required' }, { status: 401 });
    if (path === '/v1/passkeys/login' && req.headers.get('X-Device-Name') === 'iPhone') return Response.json(grant);
    return denied();
  });
  await assert.rejects(api.login(login), { code: 'totp_required' });
  assert.deepEqual(await api.anonymous('/passkeys/options', { method: 'POST' }), { challenge_id: 'temporary' });
  assert.equal(api.current(), null);
  assert.deepEqual(await storage.read(), {});
  assert.equal(requests.length, 2);
  assert.ok(requests.every(req => !req.headers.has('Authorization') && !req.headers.has('X-Session-Id')));
  assert.deepEqual(await api.authenticate('/passkeys/login', { challenge_id: 'temporary' }), session);
  await assert.rejects(api.anonymous('/recovery/start', { method: 'POST' }), { status: 401 });
  assert.equal(requests.length, 4);
  assert.equal(requests.at(-1)?.headers.has('Authorization'), false);
  assert.deepEqual(api.current(), session);
});

test('a pending device approval does not persist credentials or authorize requests before claim', async t => {
  const pending = { request_id: 'id', secret: 'claim-secret', phrase: 'phrase', expires_at: '2026-12-20T14:00:00Z' };
  let approved = false;
  const { api, storage, requests } = environment(t, 'ios', path => {
    if (path === '/v1/sessions') return Response.json(pending);
    if (path === '/v1/approvals/id/claim') return approved ? Response.json(grant) :
      Response.json({ code: 'approval_pending' }, { status: 409 });
    return denied();
  });
  assert.deepEqual(await api.login(login), pending);
  const claim = () => api.authenticate('/approvals/id/claim', { secret: pending.secret });
  await assert.rejects(claim(), { code: 'approval_pending' });
  await assert.rejects(api.request('/chats'), { code: 'session_changed' });
  assert.equal(api.current(), null);
  assert.deepEqual(await storage.read(), {});
  assert.equal(requests.length, 2);
  approved = true;
  assert.deepEqual(await claim(), session);
  assert.deepEqual(await storage.read(), { session_id: session.session_id, account_id: 'alice', refresh_token: grant.refresh_token });
  assert.ok(requests.every(req => !req.url.includes(pending.secret)));
  await assert.rejects(claim(), { code: 'session_changed' });
  assert.equal(requests.length, 3);
});

test('changing factors installs rotated tokens in the same session and fails closed on a different account', async t => {
  const renewed = { ...grant, access_token: 'access-2', refresh_token: 'refresh-2' };
  let response = renewed;
  const { api, storage, requests } = environment(t, 'ios', path => {
    if (path === '/v1/sessions') return Response.json(grant);
    if (path === '/v1/factors/change') return Response.json({ session: response });
    if (path === '/v1/reauth') return Response.json({ code: 'invalid_credentials' }, { status: 403 });
    return Response.json({});
  });
  await api.login(login);
  const change = () => api.updateSession('/factors/change', session.session_id, { action: 'key_remove' });
  await change();
  assert.deepEqual(await storage.read(), { session_id: session.session_id, account_id: 'alice', refresh_token: 'refresh-2' });
  assert.deepEqual(api.current(), session);
  await api.request('/chats');
  assert.equal(requests.at(-1)?.headers.get('Authorization'), 'Bearer access-2');
  await assert.rejects(api.updateSession('/reauth', session.session_id, {}), { code: 'invalid_credentials' });
  response = { ...grant, profile: { ...session.profile, account_id: 'other' } };
  await assert.rejects(change(), { code: 'session_changed' });
  assert.deepEqual(api.current(), session);
  assert.equal((await storage.read()).refresh_token, 'refresh-2');
  assert.ok(requests.every(req => !req.url.endsWith('/sessions/refresh')));
});

test('private media uses a session-bound URL on web and bearer headers only on iOS', async t => {
  for (const client of ['web', 'ios'] as const) {
    const { api } = environment(t, client, path =>
      path === '/v1/sessions' ? Response.json(client === 'ios' ? grant : session) : new Response('asset'));
    await api.login(login);
    const base = 'https://chat.test/v1/messages/id/attachment?variant=content';
    const source = api.mediaSource(session.session_id, 'id');
    assert.equal(source.uri, client === 'web' ? base + '&playback_session=device-A' : base);
    assert.equal(source.headers?.Authorization, client === 'web' ? undefined : 'Bearer access-1');
    assert.throws(() => api.mediaSource('wrong-session', 'id'), { code: 'session_changed' });
    const blob = await api.request<Blob>('/messages/id/attachment', { binary: true, sessionId: session.session_id });
    assert.equal(await blob.text(), 'asset');
  }
});

test('authenticated image bytes render in memory on iOS, only raster images can be displayed', async t => {
  const { api, requests } = environment(t, 'ios', path => {
    if (path === '/v1/sessions') return Response.json(grant);
    const type = path.endsWith('avatar') ? 'image/png' : path.includes('/messages/1/') ? 'image/jpeg' : 'text/html';
    return new Response(new Uint8Array([0, 127, 128, 255]), { headers: { 'Content-Type': type } });
  });
  await api.login(login);
  const controller = new AbortController();
  const get = (path: string) => api.request<ImageBytes>(path, { binary: 'image', sessionId: session.session_id });
  const avatar = await get('/profiles/alice/avatar');
  assert.equal(imageSource(avatar, controller.signal), 'data:image/png;base64,AH+A/w==');
  const photo = await get('/messages/1/attachment?variant=preview');
  assert.equal(imageSource(photo, controller.signal), 'data:image/jpeg;base64,AH+A/w==');
  assert.equal(requests.at(-1)?.headers.get('Authorization'), 'Bearer access-1');
  await assert.rejects(get('/messages/2/attachment'), { code: 'invalid_image' });
  const url = webImage(photo, controller.signal);
  assert.equal(resolveObjectURL(url)?.type, 'image/jpeg');
  controller.abort();
  assert.equal(resolveObjectURL(url), undefined);
  assert.equal(imageSource(photo, controller.signal), '');
  assert.equal(webImage(photo, controller.signal), '');
});

test('web tabs recheck after acquiring the lock, so only one consumes a refresh cookie', async t => {
  let rotations = 0;
  let expired = false;
  const { api, create, storage, requests } = environment(t, 'web', path => {
    if (path === '/v1/sessions') return Response.json(session);
    if (path === '/v1/sessions/refresh') {
      rotations++;
      expired = false;
      return Response.json(session);
    }
    if (expired) return denied();
    return Response.json(path === '/v1/sessions/current' ? session : []);
  });
  const tab = create();
  await api.login(login);
  await tab.restore();
  expired = true;
  await Promise.all([api.request('/chats'), tab.request('/chats')]);
  assert.equal(rotations, 1);
  assert.deepEqual(await storage.read(), { session_id: session.session_id });
  for (const req of requests) {
    assert.equal(req.credentials, 'same-origin');
    assert.equal(req.headers.has('Authorization'), false);
    if (req.method === 'POST') assert.equal(req.headers.get('X-CSRF-Protection'), '1');
  }
});

test('a different account after HTTP 401 cannot receive an old pending command', async t => {
  let attempts = 0;
  const { api } = environment(t, 'web', path => {
    if (path === '/v1/sessions') return Response.json(session);
    if (path === '/v1/sessions/current') return Response.json({
      session_id: 'device-B', profile: { ...session.profile, account_id: 'bob' },
    });
    attempts++;
    return denied();
  });
  await api.login(login);
  const post = () => api.request('/chats', { method: 'POST', sessionId: 'device-A' });
  await assert.rejects(post(), { code: 'session_changed' });
  assert.equal(api.current()?.session_id, 'device-B');
  await assert.rejects(post(), { code: 'session_changed' });
  assert.equal(attempts, 1);
});

test('linked registration sends the ID and code together to the selected server, never retries a mismatch', async t => {
  const { api, requests } = environment(t, 'ios', () => Response.json({ code: 'invalid_invite' }, { status: 400 }));
  const body = { ...login, username: 'alica', display_name: 'Алиса', code: 'private' };
  const link = { origin: 'https://chat.test', id: crypto.randomUUID() };
  await assert.rejects(api.register(body, { ...link, origin: 'https://other.test' }), { code: 'invite_server_changed' });
  assert.equal(requests.length, 0);
  await assert.rejects(api.register(body, link), { code: 'invalid_invite' });
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, 'https://chat.test/v1/registrations');
  assert.deepEqual(await requests[0].json(), { ...body, invite_id: link.id });
  await assert.rejects(api.register(body), { code: 'invalid_invite' });
  assert.deepEqual(await requests[1].json(), body);
});

test('forbidden chat and offline errors preserve session, logout clears secrets', async t => {
  const { api, storage, requests } = environment(t, 'ios', path => {
    if (path === '/v1/registrations') return Response.json(grant);
    if (path === '/v1/sessions/device-A') return new Response(null, { status: 204 });
    if (path === '/v1/chats') throw new TypeError('offline');
    return Response.json({ code: 'forbidden' }, { status: 403 });
  });
  await api.register({ ...login, username: 'alica', display_name: 'Алиса', code: 'once' });
  await assert.rejects(api.request('/chats/1'), { status: 403, code: 'forbidden' });
  await assert.rejects(api.request('/chats'), { status: 0 });
  assert.equal(requests.length, 3);
  assert.deepEqual(api.current(), session);
  await api.logout();
  assert.equal(api.current(), null);
  assert.deepEqual(await storage.read(), {});
  assert.equal(new URL(requests.at(-2)!.url).pathname, '/v1/notifications/device');
  assert.equal(requests.at(-2)?.method, 'DELETE');
});

test('a slow response from an earlier session is discarded after logout', async t => {
  const slow = Promise.withResolvers<Response>();
  const { api } = environment(t, 'web', path => {
    if (path === '/v1/sessions') return Response.json(session);
    if (path === '/v1/sessions/device-A') return new Response(null, { status: 204 });
    return slow.promise;
  });
  await api.login(login);
  const pending = api.request('/chats');
  await api.logout();
  slow.resolve(Response.json([{ private: true }]));
  await assert.rejects(pending, { code: 'session_changed' });
});

test('web logout suspends push first and still revokes the session if IndexedDB fails', async t => {
  const actions: string[] = [];
  const { api, storage } = environment(t, 'web', path => {
    if (path === '/v1/sessions') return Response.json(session);
    actions.push(path);
    return new Response(null, { status: 204 });
  });
  storage.suspendNotifications = async id => { actions.push(id); throw new Error('unavailable'); };
  await api.login(login);
  await api.logout();
  assert.deepEqual(actions, ['device-A', '/v1/sessions/device-A']);
  assert.equal(api.current(), null);
});

test('only versioned, bounded WSS signals can target a single chat', () => {
  const chatId = '94862582-aa73-4be9-8aaf-8277ffde911e';
  const event = { v: 1, type: 'chat.changed', chat_id: chatId, last_event_seq: '9007199254740993' };
  assert.deepEqual(decodeEvent(JSON.stringify(event)), { chatId, lastEventSeq: event.last_event_seq });
  assert.deepEqual(decodeEvent('{"v":1,"type":"ready"}'), { presence: false, calls: false, video: false });
  assert.deepEqual(decodeEvent('{"v":1,"type":"ready","presence":true}'), { presence: true, calls: false, video: false });
  assert.deepEqual(decodeEvent('{"v":1,"type":"ready","calls":true}'), { presence: false, calls: true, video: false });
  assert.deepEqual(decodeEvent('{"v":1,"type":"ready","calls":true,"video":true}'),
    { presence: false, calls: true, video: true });
  assert.deepEqual(decodeEvent('{"v":1,"type":"ready","video":true}'),
    { presence: false, calls: false, video: false });
  assert.equal(decodeEvent('{"v":1,"type":"call.changed"}'), 'call.changed');
  assert.equal(decodeEvent('{"v":1,"type":"presence.changed"}'), 'presence.changed');
  assert.equal(decodeEvent('{"v":1,"type":"ping"}'), 'ping');
  assert.equal(decodeEvent(JSON.stringify({ ...event, v: 2 })), 'resync');
  assert.equal(decodeEvent(JSON.stringify({ ...event, last_event_seq: '9223372036854775808' })), 'resync');
  assert.equal(decodeEvent(JSON.stringify({ ...event, chat_id: '../messages' })), 'resync');
  assert.equal(decodeEvent(JSON.stringify({ ...event, unknown: 'ы'.repeat(2048) })), 'resync');
  assert.equal(decodeEvent('invalid'), 'resync');
});

test('a socket authenticates with a fresh ticket after disconnection and stops on logout', async t => {
  const { api, requests } = environment(t, 'web', path => {
    if (path === '/v1/sessions') return Response.json(session);
    if (path === '/v1/sessions/device-A') return new Response(null, { status: 204 });
    return Response.json({ ticket: 'ticket-' + requests.length });
  });
  await api.login(login);
  const sockets: WebSocket[] = [];
  const sent: string[] = [];
  const updates: Array<Change | undefined> = [];
  t.mock.method(api, 'openSocket', () => {
    const ws = {
      send(data: string) { sent.push(data); },
      close() { ws.onclose?.(new CloseEvent('close')); },
    } as WebSocket;
    sockets.push(ws);
    return ws;
  });
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const states: boolean[][] = [];
  const stop = connect(api, id => updates.push(id), (...args) => states.push(args));
  t.after(stop);
  await new Promise<void>(resolve => setImmediate(resolve));
  const first = sockets[0];
  first.onopen?.(new Event('open'));
  first.onmessage?.(new MessageEvent('message', { data: '{"v":1,"type":"ping"}' }));
  first.onmessage?.(new MessageEvent('message', { data: '{"v":1,"type":"ready","presence":true,"calls":true,"group_calls":true}' }));
  first.onmessage?.(new MessageEvent('message', { data: '{"v":1,"type":"room.changed"}' }));
  first.onmessage?.(new MessageEvent('message', { data: '{"v":1,"type":"call.changed"}' }));
  first.onmessage?.(new MessageEvent('message', { data: '{"v":1,"type":"user.changed"}' }));
  first.onmessage?.(new MessageEvent('message', { data: '{"v":1,"type":"presence.changed"}' }));
  first.onmessage?.(new MessageEvent('message', { data: '{"v":1,"type":"ping"}' }));
  assert.deepEqual(updates, [undefined, 'room.changed', 'call.changed', 'user.changed', 'presence.changed']);
  // A silent half-open socket is replaced even if the OS never delivers close.
  t.mock.timers.tick(30001);
  t.mock.timers.tick(1300);
  await new Promise<void>(resolve => setImmediate(resolve));
  sockets[1].onopen?.(new Event('open'));
  first.onmessage?.(new MessageEvent('message', { data: '{"v":1,"type":"ping"}' }));
  assert.deepEqual(sent, ['{"ticket":"ticket-2"}', '{"v":1,"type":"pong"}', '{"ticket":"ticket-3"}']);
  sockets[1].onmessage?.(new MessageEvent('message', { data: '{"v":1,"type":"ready","presence":true}' }));
  // Loss before the very first ping must also clear the old presence snapshot.
  t.mock.timers.tick(30001);
  t.mock.timers.tick(1300);
  await new Promise<void>(resolve => setImmediate(resolve));
  sockets[2].onopen?.(new Event('open'));
  sockets[2].onmessage?.(new MessageEvent('message', { data: '{"v":1,"type":"ready"}' }));
  sockets[2].onmessage?.(new MessageEvent('message', { data: '{"v":1,"type":"call.changed"}' }));
  assert.equal(updates.filter(event => event === 'call.changed').length, 1);
  // A legacy server never promised heartbeats. Keep chat delivery connected.
  t.mock.timers.tick(60000);
  sockets[2].onmessage?.(new MessageEvent('message', { data: '{"v":1,"type":"room.changed"}' }));
  assert.equal(updates.filter(event => event === 'room.changed').length, 1);
  assert.deepEqual(states, [[true, true, true, false, true], [false, false, false, false, false], [true, true, false, false, false],
    [false, false, false, false, false], [true, false, false, false, false]]);
  await api.logout();
  t.mock.timers.tick(60000);
  await new Promise<void>(resolve => setImmediate(resolve));
  assert.equal(sockets.length, 3);
});

test('typing is negotiated, does not trigger HTTP resync and cannot cross sockets', async t => {
  const { api, requests } = environment(t, 'web', path => path === '/v1/sessions'
    ? Response.json(session) : Response.json({ ticket: 'ticket' }));
  await api.login(login);
  const sent: string[] = [];
  const ws = { readyState: 1, send(data: string) { sent.push(data); }, close() {} } as WebSocket;
  t.mock.method(api, 'openSocket', () => ws);
  const incoming: unknown[] = [];
  let writer: import('../src/api/transport/events.ts').TypingWriter | undefined;
  let updates = 0;
  const stop = connect(api, () => updates++, undefined, true, {
    connected(send) { writer = send; }, receive(event) { incoming.push(event); },
  });
  await new Promise<void>(resolve => setImmediate(resolve));
  const emit = (event: object) => ws.onmessage?.(new MessageEvent('message', { data: JSON.stringify(event) }));
  const signal = { v: 1, type: 'typing', chat_id: crypto.randomUUID(), source: crypto.randomUUID(), active: true };
  emit(signal);
  emit({ v: 1, type: 'ready', typing: true });
  emit({ ...signal, active: 1 });
  emit({ ...signal, extra: true });
  emit(signal);
  const send = writer!;
  send(signal.chat_id, 'own', true);
  stop();
  send(signal.chat_id, 'own', false);
  emit(signal);
  assert.equal(updates, 1);
  assert.equal(requests.length, 2);
  assert.deepEqual(incoming, [{ chatId: signal.chat_id, source: signal.source, active: true }]);
  assert.deepEqual(sent.map(data => JSON.parse(data)),
    [{ v: 1, type: 'typing', chat_id: signal.chat_id, membership_id: 'own', active: true }]);
});

test('the recognizer receives only bounded full M4A attachments from the active session', async t => {
  const audio = Uint8Array.of(0, 0, 0, 12, 102, 116, 121, 112, 77, 52, 65, 32);
  let length = audio.byteLength;
  let mime = 'audio/mp4';
  const { api } = environment(t, 'ios', (path, request) => {
    if (path === '/v1/sessions') return Response.json(grant);
    assert.equal(request.headers.get('authorization'), 'Bearer access-1');
    assert.equal(request.headers.get('x-session-id'), session.session_id);
    return new Response(audio, { headers: { 'content-type': mime, 'content-length': String(length) } });
  });
  await api.login(login);
  const read = () => api.request<ArrayBuffer>('/messages/1/attachment?variant=content', { binary: 'voice' });
  assert.deepEqual(new Uint8Array(await read()), audio);
  for (length of [0, 24, 4 * 1024 ** 2]) await assert.rejects(read(), { code: 'invalid_voice' });
  length = audio.byteLength;
  mime = 'audio/mpeg';
  await assert.rejects(read(), { code: 'invalid_voice' });
  mime = 'audio/mp4';
  audio[4] = 0;
  await assert.rejects(read(), { code: 'invalid_voice' });
});
