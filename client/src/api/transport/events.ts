import type { Transport } from './http';

const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

export type Change = 'user.changed' | { chatId: string; lastEventSeq: string };

export function decodeEvent(data: unknown): 'ready' | 'resync' | Change {
  if (typeof data !== 'string' || data.length > 4096
    || new TextEncoder().encode(data).length > 4096) return 'resync';
  try {
    const event = JSON.parse(data);
    if (event?.v !== 1) return 'resync';
    if (event.type === 'ready') return 'ready';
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
  onStatus?: (connected: boolean) => void,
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
    onStatus?.(false);
    timer = setTimeout(start, Math.min(30000, delay * (1 + Math.random() / 4)));
    delay = Math.min(30000, delay * 2);
  }

  async function start() {
    try {
      const { ticket } = await api.request<{ ticket: string }>('/sessions/ws-tickets', {
        method: 'POST', signal, sessionId,
      });
      if (signal.aborted) return;
      const ws = api.openSocket();
      socket = ws;
      let ready = false;
      timer = setTimeout(() => {
        if (socket === ws) {
          ws.close();
          retry();
        }
      }, 10000);
      ws.onopen = () => {
        if (socket === ws) ws.send(JSON.stringify({ ticket }));
      };
      ws.onmessage = ({ data }) => {
        if (socket !== ws) return;
        const event = decodeEvent(data);
        if (event === 'ready') {
          clearTimeout(timer);
          ready = true;
          delay = 1000;
          onStatus?.(true);
          onChange();
        } else if (event === 'resync') {
          onChange();
        } else if (ready) {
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
