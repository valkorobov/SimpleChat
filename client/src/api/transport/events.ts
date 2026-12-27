import type { Transport } from './http';

const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

export type Change = 'user.changed' | 'presence.changed' | 'call.changed' | { chatId: string; lastEventSeq: string };
type Ready = { presence: boolean; calls: boolean; video: boolean };

export function decodeEvent(data: unknown): Ready | 'resync' | 'ping' | Change {
  if (typeof data !== 'string' || data.length > 4096
    || new TextEncoder().encode(data).length > 4096) return 'resync';
  try {
    const event = JSON.parse(data);
    if (event?.v !== 1) return 'resync';
    if (event.type === 'ready') {
      const calls = event.calls === true;
      return { presence: event.presence === true, calls, video: calls && event.video === true };
    }
    if (event.type === 'ping') return 'ping';
    if (event.type === 'presence.changed') return 'presence.changed';
    if (event.type === 'call.changed') return 'call.changed';
    if (event.type === 'user.changed') return 'user.changed';
    if (event.type === 'chat.changed' && typeof event.chat_id === 'string'
      && uuid.test(event.chat_id) && typeof event.last_event_seq === 'string'
      && /^[1-9]\d{0,18}$/.test(event.last_event_seq)
      && BigInt(event.last_event_seq) <= 9223372036854775807n) {
      return { chatId: event.chat_id, lastEventSeq: event.last_event_seq };
    }
  } catch {
    // Unexpected frames can only trigger an authenticated HTTP reconciliation.
  }
  return 'resync';
}

export function connect(
  api: Transport,
  onChange: (change?: Change) => void,
  onStatus?: (connected: boolean, presence: boolean, calls: boolean, video: boolean) => void,
  presence = true,
): () => void {
  const sessionId = api.current()?.session_id;
  if (!sessionId) return () => {};
  const controller = new AbortController();
  const { signal } = controller;
  let socket: WebSocket | undefined;
  let timer: ReturnType<typeof setTimeout>;
  let delay = 1000;

  function retry() {
    if (signal.aborted) return;
    clearTimeout(timer);
    socket = undefined;
    onStatus?.(false, false, false, false);
    timer = setTimeout(start, Math.min(30000, delay * (1 + Math.random() / 4)));
    delay = Math.min(30000, delay * 2);
  }

  async function start() {
    try {
      const { ticket } = await api.request<{ ticket: string }>('/sessions/ws-tickets', {
        method: 'POST', signal, sessionId,
      });
      if (signal.aborted) return;
      const ws = api.openSocket(presence);
      socket = ws;
      let ready: Ready | undefined;
      function reconnect() {
        if (socket === ws) {
          retry();
          ws.close();
        }
      }
      function expectPing() {
        // A half-open socket may never report an error on mobile networks.
        clearTimeout(timer);
        timer = setTimeout(reconnect, 30000);
      }
      timer = setTimeout(reconnect, 10000);
      ws.onopen = () => {
        if (socket === ws) ws.send(JSON.stringify({ ticket }));
      };
      ws.onmessage = ({ data }) => {
        if (socket !== ws) return;
        const event = decodeEvent(data);
        if (typeof event === 'object' && 'presence' in event) {
          clearTimeout(timer);
          ready = event;
          if (ready.presence) expectPing();
          delay = 1000;
          onStatus?.(true, ready.presence, ready.calls, ready.video);
          onChange();
        } else if (event === 'ping') {
          if (!ready?.presence) return;
          expectPing();
          try { ws.send(JSON.stringify({ v: 1, type: 'pong' })); }
          catch { reconnect(); }
        } else if (event === 'resync') {
          onChange();
        } else if (ready && (event !== 'call.changed' || ready.calls)) {
          onChange(event);
        }
      };
      ws.onclose = () => {
        if (socket === ws) retry();
      };
    } catch {
      retry();
    }
  }

  const unsubscribe = api.subscribe(session => {
    if (session?.session_id !== sessionId) stop();
  });
  function stop() {
    unsubscribe();
    controller.abort();
    clearTimeout(timer);
    const previous = socket;
    socket = undefined;
    previous?.close();
  }
  void start();
  return stop;
}
