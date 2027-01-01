import type { components } from '../generated/schema';
import type { RegistrationLink } from '../../platform/invitePath';
type Schema = components['schemas'];
export type Login = Schema['Login'];
export type Registration = Schema['Registration'];
export type Session = Schema['CurrentSession'];

type Grant = Schema['IssuedSession'];
export type LoginApproval = Schema['Pending'];

export type StoredSession = {
  session_id?: string;
  account_id?: string;
  refresh_token?: string;
  operation?: { id: string; started: number };
};

export interface Credentials {
  client: 'ios' | 'web';
  deviceHeaders?: { 'X-Device-Name': string; 'X-Device-OS': string; 'X-App-Version': string };
  origin(): string;
  read(): Promise<StoredSession>;
  write(record: StoredSession | null, options?: { localOnly: true }): Promise<void>;
  exclusive<T>(job: () => Promise<T>): Promise<T>;
  observe?(callback: (id?: string) => void): () => void;
  suspendNotifications?(sessionId: string): Promise<void>;
}

export type ImageBytes = { mime: 'image/jpeg' | 'image/png'; data: ArrayBuffer };

export type RequestOptions = {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
  body?: unknown;
  headers?: Record<string, string>;
  signal?: AbortSignal;
  sessionId?: string;
  activity?: boolean;
  binary?: boolean | 'image' | 'voice';
};

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly current?: Schema['MessageResponse'];
  readonly profile?: Schema['OwnProfile'];
  readonly usernameChangeAvailableAt?: string;
  readonly retryAfterMs?: number;

  constructor(status: number, code: string, current?: Schema['MessageResponse'],
    conflict?: { profile?: Schema['OwnProfile']; username_change_available_at?: string }, retryAfter?: string | null) {
    super(code);
    this.status = status;
    this.code = code;
    this.current = current;
    if (code === 'profile_conflict') this.profile = conflict?.profile;
    if (code === 'username_cooldown') this.usernameChangeAvailableAt = conflict?.username_change_available_at;
    if (status === 429 && retryAfter) {
      const delay = /^\d+$/.test(retryAfter) ? Number(retryAfter) * 1000 : Date.parse(retryAfter) - Date.now();
      if (Number.isSafeInteger(delay) && delay > 0) this.retryAfterMs = delay;
    }
    this.name = 'ApiError';
  }
}

const unauthorized = (error: unknown) => error instanceof ApiError && error.status === 401;
const cancelled = () => new ApiError(0, 'cancelled');

export class Transport {
  private readonly storage: Credentials;
  private readonly randomId: () => string;
  private session: Session | null = null;
  private access?: string;
  private revision = 0;
  private profileVersion = 0;
  private listeners = new Set<(session: Session | null) => void>();
  private pending = new Set<AbortController>();
  private checking?: Promise<Session | null>;
  private unobserve?: () => void;

  constructor(storage: Credentials, randomId: () => string) {
    this.storage = storage;
    this.randomId = randomId;
  }

  current = (): Session | null => this.session;

  private async revokeLocal() {
    if (this.storage.client === 'ios') this.setSession(null, undefined, true);
    await this.storage.write(null);
    if (this.storage.client === 'web') this.setSession(null);
  }

  subscribe = (listener: (session: Session | null) => void) => {
    this.listeners.add(listener);
    if (!this.unobserve) {
      this.unobserve = this.storage.observe?.(id => {
        if (id === this.session?.session_id) return;
        this.setSession(null);
        if (id) void this.restore().catch(() => { /* Recheck on foreground. */ });
      });
    }
    return () => {
      this.listeners.delete(listener);
      if (!this.listeners.size) {
        this.unobserve?.();
        this.unobserve = undefined;
      }
    };
  };

  // Only install the original session projection. Bio, permissions and
  // rename deadlines belong exclusively to the in-memory owner query.
  applyProfile(sessionId: string, profile: Schema['OwnProfile']) {
    const active = this.session;
    if (!active || active.session_id !== sessionId || active.profile.account_id !== profile?.account_id) {
      throw new ApiError(401, 'session_changed');
    }
    const { account_id, username, display_name, profile_version } = profile;
    if (!Number.isSafeInteger(profile_version) || profile_version < 1 ||
        typeof username !== 'string' || typeof display_name !== 'string') {
      throw new ApiError(502, 'invalid_profile');
    }
    if (profile_version < this.profileVersion) return false;
    this.profileVersion = profile_version;
    this.publishSession({ session_id: sessionId, profile: { account_id, username, display_name } });
    return true;
  }

  private setSession(value: Session | null, access?: string, revoked = false) {
    if (this.session?.session_id !== value?.session_id) {
      this.revision++;
      this.profileVersion = 0;
      for (const controller of this.pending) controller.abort();
      this.access = undefined;
    }
    if (access) this.access = access;
    // Login and refresh responses carry no profile version. A token refresh
    // started before a profile edit may complete after the edit.
    if (this.session && value && this.profileVersion) return;
    this.publishSession(value, revoked);
  }

  private publishSession(value: Session | null, revoked = false) {
    // On a cold iOS launch the reader may already be visible even though
    // the transport has never installed a session.
    if (!revoked && this.session?.session_id === value?.session_id
      && this.session?.profile.username === value?.profile.username
      && this.session?.profile.display_name === value?.profile.display_name) return;
    this.session = value;
    for (const listener of this.listeners) listener(value);
  }

  openSocket(presence = true) {
    const url = this.storage.origin().replace(/^http/, 'ws') + '/v1/events?' + (presence ? 'presence=1&' : '') + 'calls=1&video=1' + (presence ? '&typing=1&rooms=1' : '');
    if (this.storage.client === 'web') return new WebSocket(url);
    // React Native supports a third argument for native handshake headers.
    const NativeSocket: new (url: string, protocols: undefined,
      options: { headers: Record<string, string> }) => WebSocket = WebSocket;
    return new NativeSocket(url, undefined, { headers: { 'X-SimpleChat-Client': 'ios' } });
  }

  // Native players and the system document downloader read files directly.
  // Keep the access credential in request headers, never in the asset URL.
  mediaSource(sessionId: string, messageId: string) {
    if (this.session?.session_id !== sessionId) throw new ApiError(401, 'session_changed');
    const path = '/v1/messages/' + encodeURIComponent(messageId) + '/attachment?variant=content';
    const uri = this.storage.origin() + path;
    if (this.storage.client === 'web') return { uri: uri + '&playback_session=' + encodeURIComponent(sessionId) };
    if (!this.access) throw new ApiError(401, 'session_changed');
    return { uri, headers: {
      'X-SimpleChat-Client': 'ios', 'X-Session-Id': sessionId, Authorization: 'Bearer ' + this.access,
    } };
  }

  private async send<T>(path: string, options: RequestOptions = {}, omitCookies = false): Promise<T> {
    const { method = 'GET', signal, sessionId, body, activity } = options;
    if (signal?.aborted) throw cancelled();
    const web = this.storage.client === 'web';
    const headers: Record<string, string> = {
      ...options.headers,
      'X-SimpleChat-Client': this.storage.client,
    };
    if (sessionId) headers['X-Session-Id'] = sessionId;
    if (activity) headers['X-User-Activity'] = '1';
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (web && method !== 'GET') headers['X-CSRF-Protection'] = '1';
    if (!web && this.access && sessionId) headers.Authorization = 'Bearer ' + this.access;

    const controller = new AbortController();
    const abort = () => controller.abort();
    this.pending.add(controller);
    signal?.addEventListener('abort', abort);
    const timeout = setTimeout(abort, options.binary ? 120000 : 10000);
    try {
      const response = await fetch(this.storage.origin() + '/v1' + path, {
        method, headers, signal: controller.signal, credentials: web && !omitCookies ? 'same-origin' : 'omit',
        cache: 'no-store', redirect: 'error', body: JSON.stringify(body),
      });
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        const code = data?.code ?? data?.error?.code ?? 'http_error';
        throw new ApiError(response.status, code,
          response.status === 409 && code === 'version_conflict' ? data?.current : undefined,
          response.status === 409 && path === '/me/profile' ? data : undefined,
          response.headers.get('Retry-After'));
      }
      if (options.binary === 'image') {
        // Only the two raster formats emitted by our media worker are displayable.
        const mime = response.headers.get('content-type')?.split(';')[0].trim().toLowerCase();
        if (mime !== 'image/png' && mime !== 'image/jpeg') throw new ApiError(0, 'invalid_image');
        return { mime, data: await response.arrayBuffer() } satisfies ImageBytes as T;
      }
      if (options.binary === 'voice') {
        const mime = response.headers.get('content-type')?.split(';')[0].trim().toLowerCase();
        const length = Number(response.headers.get('content-length'));
        if (response.status !== 200 || mime !== 'audio/mp4' || !Number.isInteger(length) ||
            length < 12 || length >= 4 * 1024 ** 2) throw new ApiError(422, 'invalid_voice');
        const audio = await response.arrayBuffer();
        if (audio.byteLength !== length || new DataView(audio).getUint32(4) !== 0x66747970) {
          throw new ApiError(422, 'invalid_voice');
        }
        return audio as T;
      }
      if (options.binary) return await response.blob() as T;
      return response.status === 204 ? undefined as T : await response.json();
    } catch (error) {
      if (error instanceof ApiError) throw error;
      if (signal?.aborted) throw cancelled();
      throw new ApiError(0, 'network_error');
    } finally {
      clearTimeout(timeout);
      signal?.removeEventListener('abort', abort);
      this.pending.delete(controller);
    }
  }

  private async accept(grant: Grant): Promise<Session> {
    const { session_id, profile, access_token, refresh_token } = grant;
    const native = this.storage.client === 'ios';
    if (!session_id || !profile?.account_id || (native && (!access_token || !refresh_token))) {
      throw new ApiError(0, 'invalid_session_response');
    }
    await this.storage.write(native ? {
      session_id, account_id: profile.account_id, refresh_token: refresh_token ?? undefined,
    } : { session_id });
    const session = { session_id, profile };
    this.setSession(session, native ? access_token ?? undefined : undefined);
    return this.session!;
  }

  // A pre-login challenge cannot refresh, impersonate, or replace a session.
  anonymous<T>(path: string, options: Omit<RequestOptions, 'sessionId'> & { omitCookies?: boolean } = {}) {
    return this.send<T>(path, { ...options, sessionId: undefined }, options.omitCookies);
  }

  async authenticate(path: string, body: unknown, signal?: AbortSignal): Promise<Session | LoginApproval> {
    // A queued login must still target the server shown when the form was submitted.
    const origin = this.storage.origin();
    return this.storage.exclusive(async () => {
      if (this.session || (await this.storage.read()).session_id || this.storage.origin() !== origin) {
        throw new ApiError(401, 'session_changed');
      }
      const result = await this.send<Grant | LoginApproval>(path, {
        method: 'POST', body, signal, headers: this.storage.deviceHeaders,
      });
      if ('request_id' in result) return result;
      return this.accept(result);
    });
  }

  login(body: Login) {
    return this.authenticate('/sessions', body);
  }

  async register(body: Registration, link?: RegistrationLink) {
    if (link && this.storage.origin() !== link.origin) throw new ApiError(400, 'invite_server_changed');
    return this.authenticate('/registrations', link ? { ...body, invite_id: link.id } : body);
  }

  // Credential changes may rotate both tokens. Hold the same lock as refresh
  // and logout so another tab cannot consume or overwrite the new pair.
  updateSession<T extends { session?: Grant | null }>(path: string, sessionId: string, body: unknown) {
    return this.storage.exclusive(async () => {
      const ensureCurrent = () => {
        if (this.session?.session_id !== sessionId) throw new ApiError(401, 'session_changed');
      };
      ensureCurrent();
      if ((await this.storage.read()).session_id !== sessionId) throw new ApiError(401, 'session_changed');
      const send = () => this.send<T>(path, { method: 'POST', activity: true, sessionId, body });
      let result: T;
      try {
        result = await send();
      } catch (error) {
        if (!(error instanceof ApiError && error.status === 401 && error.code === 'invalid_session')) throw error;
        if ((await this.check())?.session_id !== sessionId) throw error;
        result = await send();
      }
      ensureCurrent();
      if (result.session) {
        if (result.session.session_id !== sessionId || result.session.profile?.account_id !== this.session?.profile.account_id) {
          throw new ApiError(401, 'session_changed');
        }
        await this.accept(result.session);
      }
      return result;
    });
  }

  private async rotate(stored: StoredSession): Promise<Session> {
    const now = Date.now();
    const operation = stored.operation && now - stored.operation.started < 30000
      ? stored.operation : { id: this.randomId(), started: now };
    await this.storage.write({ ...stored, operation });
    const request = () => this.send<Grant>('/sessions/refresh', {
      method: 'POST',
      body: { refresh_request_id: operation.id, refresh_token: stored.refresh_token },
    });
    let grant: Grant;
    try {
      grant = await request();
    } catch (error) {
      if (!(error instanceof ApiError && error.code === 'network_error')
        || Date.now() - operation.started >= 30000) throw error;
      grant = await request();
    }
    if (stored.account_id && (grant.session_id !== stored.session_id ||
      grant.profile?.account_id !== stored.account_id)) throw new ApiError(401, 'session_changed');
    return this.accept(grant);
  }

  // With the lock held, recheck access: another tab may already have rotated.
  private async check(): Promise<Session | null> {
    const stored = await this.storage.read();
    const web = this.storage.client === 'web';
    try {
      if (web || (this.access && stored.session_id)) {
        try {
          const session = await this.send<Session>('/sessions/current', {
            sessionId: web ? undefined : stored.session_id,
          });
          if (web) await this.storage.write({ session_id: session.session_id });
          else if (session.session_id !== stored.session_id ||
            (stored.account_id && session.profile?.account_id !== stored.account_id)) {
            throw new ApiError(401, 'session_changed');
          }
          this.setSession(session);
          return this.session;
        } catch (error) {
          if (!unauthorized(error)) throw error;
        }
      }
      if (!web && !stored.refresh_token) {
        this.setSession(null);
        return null;
      }
      return await this.rotate(stored);
    } catch (error) {
      if (!unauthorized(error)) throw error;
      await this.revokeLocal();
      return null;
    }
  }

  restore = (): Promise<Session | null> => {
    if (!this.checking) {
      this.checking = this.storage.exclusive(() => this.check()).finally(() => {
        this.checking = undefined;
      });
    }
    return this.checking;
  };

  // Only for a failed native cold start, after explicit confirmation. A live
  // session still requires logout and revocation on its original server.
  forgetUnrestoredSession() {
    return this.storage.exclusive(async () => {
      if (this.storage.client !== 'ios' || this.session) throw new ApiError(401, 'session_changed');
      await this.storage.write(null, { localOnly: true });
    });
  }

  async request<T>(path: string, options: RequestOptions = {}): Promise<T> {
    const revision = this.revision;
    const sessionId = options.sessionId ?? this.session?.session_id;
    const ensureCurrent = () => {
      if (!sessionId || revision !== this.revision || this.session?.session_id !== sessionId) {
        throw new ApiError(401, 'session_changed');
      }
      if (options.signal?.aborted) throw cancelled();
    };
    const attempt = async () => {
      ensureCurrent();
      const value = await this.send<T>(path, { ...options, sessionId });
      ensureCurrent();
      return value;
    };
    try {
      return await attempt();
    } catch (error) {
      ensureCurrent();
      if (!unauthorized(error)) throw error;
      if (!await this.restore()) throw error;
      return attempt();
    }
  }

  async logout(): Promise<void> {
    const sessionId = this.session?.session_id;
    if (!sessionId) return;
    await this.storage.exclusive(async () => {
      if ((await this.storage.read()).session_id !== sessionId) {
        this.setSession(null);
        return;
      }
      // Another tab cannot resume previews via restore() during revocation.
      await this.storage.suspendNotifications?.(sessionId).catch(() => {});
      const revoke = () => this.send<void>('/sessions/' + sessionId, { method: 'DELETE', sessionId });
      // Session revocation remains authoritative even if push is unavailable.
      if (this.storage.client === 'ios') {
        await this.send('/notifications/device', { method: 'DELETE', sessionId }).catch(() => {});
      }
      try {
        await revoke();
      } catch (error) {
        if (!unauthorized(error)) throw error;
        if ((await this.check())?.session_id !== sessionId) return;
        await revoke();
      }
      await this.revokeLocal();
    });
  }
}
