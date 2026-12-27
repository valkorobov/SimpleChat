import { connect } from '../../api/transport/events.ts'
import type { Transport } from '../../api/transport/http.ts'
import type { Chat } from '../../api/chat'
import { callable, callError, CallAPI, type Call, type Calls, type CallState, type CallStatus } from './model.ts'
import { VoicePeer } from './peer.ts'

function stop(stream?: MediaStream) {
  stream?.getTracks().forEach(track => track.stop())
}

function microphoneError(reason: unknown) {
  if (reason instanceof Error && reason.name === 'NotAllowedError') {
    return 'Разрешите доступ к микрофону в настройках сайта.'
  }
  return 'Микрофон недоступен. Проверьте подключение и разрешения.'
}

// A short double pulse when the browser permits playback. A muted chat
// never creates an audio context or plays an incoming sound.
function ring() {
  if (!window.AudioContext) return
  const audio = new AudioContext()
  const pulse = () => {
    if (audio.state !== 'running') return
    const source = audio.createOscillator()
    const gain = audio.createGain()
    const at = audio.currentTime
    source.frequency.value = 440
    gain.gain.value = 0
    for (const offset of [0, .35]) {
      gain.gain.linearRampToValueAtTime(0, at + offset)
      gain.gain.linearRampToValueAtTime(.055, at + offset + .02)
      gain.gain.linearRampToValueAtTime(0, at + offset + .27)
    }
    source.connect(gain).connect(audio.destination)
    source.start(at)
    source.stop(at + .62)
  }
  void audio.resume().then(pulse).catch(() => {})
  const timer = setInterval(pulse, 3000)
  return () => { clearInterval(timer); void audio.close().catch(() => {}) }
}

export function browserCalls(transport: Transport, sessionId: string, uuid: () => string,
  update: (state: CallState) => void): Calls {
  const endpoint = uuid()
  const api = new CallAPI(transport, sessionId, () => endpoint, uuid)
  let live = false
  let view: CallStatus | undefined
  let current: Call | undefined
  let local: MediaStream | undefined
  let peer: VoicePeer | undefined
  let silence: (() => void) | undefined
  let deadline: ReturnType<typeof setTimeout> | undefined
  let poll: ReturnType<typeof setInterval> | undefined
  let read: AbortController | undefined
  let reread = false
  let operation = 0
  let pending = false

  function display(next: CallStatus) {
    view = next
    update({ call: view })
  }

  function patch(changes: Partial<CallStatus>) {
    if (view) display({ ...view, ...changes })
  }

  function invalidateRead() {
    read?.abort()
    read = undefined
    reread = false
  }

  function finish(notice?: string) {
    ++operation
    pending = false
    invalidateRead()
    clearTimeout(deadline)
    clearInterval(poll)
    silence?.()
    silence = undefined
    peer?.close()
    peer = undefined
    stop(local)
    local = undefined
    current = undefined
    view = undefined
    if (live) update({ notice })
  }

  function end(notice?: string) {
    const call = current
    finish(notice)
    // Only the answering tab owns an accepted call. A stale decline
    // must not terminate a conversation answered on a different device.
    if (call) void api.act(call.call_id, call.selected ? 'end' : 'decline').catch(() => {})
  }

  function ringing(call: Call) {
    const incoming = call.direction === 'incoming'
    current = call
    display({ phase: incoming ? 'incoming' : 'ringing', connectedAt: null, title: call.peer_name,
      chatId: call.chat_id, muted: false })
    if (incoming && !call.muted) {
      try { silence = ring() } catch { /* The visual invitation is always available. */ }
    }
    deadline = setTimeout(() => end('Нет ответа.'), 31_000)
    poll = setInterval(refresh, 2000)
  }

  function accepted(call: Call) {
    if (peer || !local) return
    current = call
    clearInterval(poll)
    clearTimeout(deadline)
    patch({ phase: 'connecting' })
    peer = new VoicePeer(api, call.call_id, call.direction === 'outgoing', local, {
      status(connected) {
        if (connected) patch({ phase: 'active', connectedAt: view?.connectedAt ?? Date.now() })
        else patch({ phase: 'reconnecting' })
      },
      playback: playbackBlocked => patch({ playbackBlocked }),
      ended: failed => failed ? end('Не удалось восстановить связь.') : finish('Звонок завершён.'),
    })
    peer.start()
  }

  function reconcile(call: Call | null | undefined) {
    if (current && call?.call_id !== current.call_id) {
      finish(current.direction === 'outgoing' && current.state === 'ringing'
        ? 'Нет ответа.' : 'Звонок завершён.')
    }
    if (!call) return
    if (call.direction === 'incoming' && call.state === 'ringing') {
      if (!current) ringing(call)
      return
    }
    if (!call.selected) {
      if (current) finish('Звонок принят на другом устройстве.')
      return
    }
    if (!current || !local) return
    if (call.state === 'accepted') accepted(call)
  }

  function refresh() {
    // Keep checking a ringing invitation even while the browser is waiting
    // for the permission dialog. A response on another tab invalidates it.
    if (!live || (pending && (!current || view?.phase !== 'permission'))) return
    if (read) { reread = true; return }
    const job = read = new AbortController()
    void api.current(job.signal).then(call => {
      if (read === job) reconcile(call)
    }).catch(() => { /* An active peer has its own authorization timeout. */ }).finally(() => {
      if (read !== job) return
      read = undefined
      if (reread) { reread = false; refresh() }
    })
  }

  async function begin(chat?: Chat) {
    if (!live || pending || (chat ? !!view || !callable(chat) : view?.phase !== 'incoming')) return
    const invite = current
    const id = ++operation
    invalidateRead()
    pending = true
    silence?.()
    silence = undefined
    display({ title: chat?.title ?? invite!.peer_name, chatId: chat?.chat_id ?? invite!.chat_id,
      connectedAt: null, muted: false, phase: 'permission' })
    if (!navigator.mediaDevices?.getUserMedia || !window.RTCPeerConnection) {
      return end('Браузер не поддерживает аудиозвонки. Проверьте HTTPS и обновите браузер.')
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false })
      if (id !== operation) return stop(stream)
      local = stream
      stream.getAudioTracks()[0].onended = () => {
        if (id === operation) end('Микрофон отключён.')
      }
    } catch (reason) {
      if (id === operation) end(microphoneError(reason))
      return
    }
    invalidateRead()
    patch({ phase: 'connecting' })
    try {
      const result = await (chat ? api.dial(chat) : api.act(invite!.call_id, 'accept'))
      if (!result?.selected || (invite && result.call_id !== invite.call_id)) {
        if (id === operation) {
          finish('Звонок уже завершён или принят на другом устройстве.')
          refresh()
        }
        return
      }
      if (id !== operation) {
        void api.act(result.call_id, 'end').catch(() => {})
        return
      }
      pending = false
      if (result.state === 'ringing') ringing(result)
      else accepted(result)
    } catch (reason) {
      if (id === operation) {
        finish(callError(reason))
        // A simultaneous incoming call may have won the reservation while
        // this tab was waiting for permission. Offer it for explicit answer.
        refresh()
      }
    }
    // A hint may have arrived while waiting for the command response.
    if (id === operation) refresh()
  }

  return {
    start() {
      live = true
      // The chat subscription closes when a tab is hidden. Retain incoming
      // calls without claiming online presence or refreshing message history.
      let hiddenSocket: (() => void) | undefined
      function visibility() {
        hiddenSocket?.()
        hiddenSocket = undefined
        if (document.hidden && transport.current()?.session_id === sessionId) {
          hiddenSocket = connect(transport, event => {
            if (!event || event === 'call.changed') refresh()
          }, undefined, false)
        }
      }
      function leave() {
        hiddenSocket?.()
        if (current?.selected) end()
        else finish()
      }
      visibility()
      document.addEventListener('visibilitychange', visibility)
      window.addEventListener('pagehide', leave)
      return () => {
        live = false
        document.removeEventListener('visibilitychange', visibility)
        window.removeEventListener('pagehide', leave)
        leave()
      }
    },
    refresh,
    dial: chat => void begin(chat),
    answer: () => void begin(),
    mute() {
      if (!local || !view) return
      for (const track of local.getAudioTracks()) track.enabled = view.muted
      patch({ muted: !view.muted })
    },
    play: () => peer?.play(),
    end: () => end(),
  }
}
