import { connect } from '../../api/transport/events.ts'
import { ApiError, type Transport } from '../../api/transport/http.ts'
import type { Chat } from '../../api/chat'
import { release } from './camera.ts'
import { blurAvailable } from './blur.ts'
import { callable, callError, CallAPI, type Call, type Calls, type CallState, type CallStatus, type Savings } from './model.ts'
import { VoicePeer } from './peer.ts'
import { backgroundCalls, dismissInvitation, ring } from './ringing.ts'
import { mobileAvailable, network, saving } from './traffic.ts'
import { CallVideo } from './video.ts'

function microphoneError(reason: unknown) {
  if (reason instanceof Error && reason.name === 'NotAllowedError') {
    return 'Разрешите доступ к микрофону в настройках сайта.'
  }
  return 'Микрофон недоступен. Проверьте подключение и разрешения.'
}

function expired(call: Call) {
  return !(Date.parse(call.expires_at) > Date.now())
}

export function browserVideoSupported() {
  return typeof window !== 'undefined' && typeof window.RTCPeerConnection?.prototype?.addTransceiver === 'function'
}

export function browserCalls(transport: Transport, sessionId: string, uuid: () => string,
  update: (state: CallState) => void): Calls {
  const endpoint = uuid()
  const capable = browserVideoSupported()
  const api = new CallAPI(transport, sessionId, () => endpoint, uuid, capable)
  let live = false
  let view: CallStatus | undefined
  let current: Call | undefined
  let local: MediaStream | undefined
  let video: CallVideo | undefined
  let retryVoice: Chat | undefined
  let peer: VoicePeer | undefined
  let silence: (() => void) | undefined
  let soundCheck = 0
  let presented: string | undefined
  let deadline: ReturnType<typeof setTimeout> | undefined
  let poll: ReturnType<typeof setInterval> | undefined
  let read: AbortController | undefined
  let reread = false
  let operation = 0
  let pending = false
  let savings: Savings = 'off'
  let blurred = false
  try {
    const stored = localStorage.getItem('calls.savings')
    if (stored === 'always' || stored === 'mobile') savings = stored
    blurred = localStorage.getItem('calls.blur') === 'true'
  } catch { /* Private browsing may disable storage. */ }
  const updateNetwork = () => video?.setSavings(savings, saving(savings))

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

  function quiet() {
    ++soundCheck
    silence?.()
    silence = undefined
  }

  async function sound() {
    if (view?.phase !== 'incoming' || !current || current.muted || expired(current)) return quiet()
    const check = ++soundCheck
    const hidden = document.hidden && await backgroundCalls(sessionId)
    if (check !== soundCheck) return
    if (hidden) return quiet()
    silence ??= ring(Date.parse(current.expires_at))
  }

  function finish(notice?: string, leaving = false) {
    ++operation
    pending = false
    invalidateRead()
    clearTimeout(deadline)
    clearInterval(poll)
    quiet()
    if (!leaving && current?.direction === 'incoming' && current.state === 'ringing') {
      void dismissInvitation(sessionId, current.call_id)
    }
    presented = undefined
    view = undefined
    video?.close()
    video = undefined
    retryVoice = undefined
    peer?.close()
    peer = undefined
    release(local)
    local = undefined
    current = undefined
    if (live) update({ notice })
  }

  function end(notice?: string) {
    const call = current
    finish(notice)
    // Only the answering tab owns an accepted call. A stale decline
    // must not terminate a conversation answered on a different device.
    if (call && (call.state !== 'ringing' || !expired(call))) {
      void api.act(call.call_id, call.selected ? 'end' : 'decline').catch(() => {})
    }
  }

  function expire() {
    if (current?.state !== 'ringing') return
    // The server owns the deadline. A local timer must never decline the
    // invitation or hang up an answer that already won on another device.
    if (current.direction === 'incoming') finish('Вызов уже недоступен')
    else invalidateRead() // An outgoing call may already have been accepted.
    refresh()
  }

  function ringing(call: Call) {
    const incoming = call.direction === 'incoming'
    current = call
    display({ ...view, phase: incoming ? 'incoming' : 'ringing', connectedAt: null, title: call.peer_name,
      chatId: call.chat_id, callId: call.call_id, muted: false, requestedVideo: capable && call.requested_media === 'video' })
    if (incoming) void sound()
    deadline = setTimeout(expire, Math.max(0, Date.parse(call.expires_at) - Date.now()))
    poll = setInterval(refresh, 2000)
  }

  function accepted(call: Call) {
    if (peer || !local) return
    if (call.direction === 'incoming') void dismissInvitation(sessionId, call.call_id)
    current = call
    clearInterval(poll)
    clearTimeout(deadline)
    const withVideo = view?.requestedVideo === true && call.answered_media === 'video'
    patch({ phase: 'connecting', callId: call.call_id, requestedVideo: false })
    video?.accepted(withVideo, call.direction === 'incoming')
    peer = new VoicePeer(api, call.call_id, call.direction === 'outgoing', local, {
      status(connected) {
        if (connected) patch({ phase: 'active', connectedAt: view?.connectedAt ?? Date.now() })
        else patch({ phase: 'reconnecting' })
      },
      playback: playbackBlocked => patch({ playbackBlocked }),
      stats: stats => patch({ stats }),
      ended: failed => failed ? end('Не удалось восстановить связь.') : finish('Звонок завершён.'),
    }, video)
    peer.start()
  }

  function reconcile(call: Call | null | undefined) {
    if (call?.state === 'ringing' && expired(call)) {
      if (call.direction === 'incoming') void dismissInvitation(sessionId, call.call_id)
      call = null
    }
    if (current && call?.call_id !== current.call_id) {
      finish(current.direction === 'outgoing' && current.state === 'ringing'
        ? 'Нет ответа.' : 'Звонок завершён.')
    }
    if (!call) return
    if (call.direction === 'incoming' && call.state === 'ringing') {
      if (retryVoice) finish()
      if (!current) ringing(call)
      else if (current.state === 'ringing') {
        current = call
        void sound()
        if (presented === call.call_id || call.muted) void dismissInvitation(sessionId, call.call_id)
      }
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
      if (current?.direction === 'outgoing' && current.state === 'ringing' && expired(current)) {
        return finish('Нет ответа.')
      }
      read = undefined
      if (reread) { reread = false; refresh() }
    })
  }

  function offerVoice(chat: Chat, videoNotice?: string) {
    release(local)
    local = undefined
    video?.close()
    video = undefined
    pending = false
    retryVoice = chat
    patch({ phase: 'permission', audioFallback: true, videoNotice })
    refresh()
  }

  async function begin(chat?: Chat, requestedVideo = false) {
    if (!live || pending || (chat ? !!view || !callable(chat) : view?.phase !== 'incoming')) return
    const invite = current
    if (invite && expired(invite)) return expire()
    const id = ++operation
    invalidateRead()
    pending = true
    quiet()
    display({ title: chat?.title ?? invite!.peer_name, chatId: chat?.chat_id ?? invite!.chat_id,
      connectedAt: null, muted: false, phase: 'permission', requestedVideo })
    if (!navigator.mediaDevices?.getUserMedia || !window.RTCPeerConnection) {
      return end('Браузер не поддерживает аудиозвонки. Проверьте HTTPS и обновите браузер.')
    }
    if (requestedVideo && !capable) {
      if (chat) return offerVoice(chat, 'В этом браузере доступен только голосовой звонок.')
      requestedVideo = false
      patch({ requestedVideo, videoNotice: 'В этом браузере доступен только голосовой звонок.' })
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false })
      if (id !== operation) return release(stream)
      local = stream
      stream.getAudioTracks()[0].onended = () => {
        if (id === operation) end('Микрофон отключён.')
      }
    } catch (reason) {
      if (id === operation) end(microphoneError(reason))
      return
    }
    video = new CallVideo(uuid, changes => { if (id === operation) patch(changes) })
    updateNetwork()
    video.blur(blurred)
    if (chat && requestedVideo) {
      const ready = await video.open()
      if (id !== operation) return
      if (document.hidden) return finish()
      if (!ready) return offerVoice(chat, view?.videoNotice ?? 'Камера недоступна.')
    }
    invalidateRead()
    if (invite) {
      if (expired(invite)) return expire()
      // Once /accept is in flight its response, not the ringing timer,
      // decides whether this tab owns the call.
      clearTimeout(deadline)
    }
    patch({ phase: 'connecting' })
    try {
      // On incoming video wait for the server to select this tab before
      // opening the camera. The other endpoints must never start capture.
      const result = await (chat ? api.dial(chat, requestedVideo)
        : api.act(invite!.call_id, 'accept', view?.requestedVideo && invite!.requested_media === 'video'))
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
        if (chat && requestedVideo && reason instanceof ApiError && reason.code === 'call_unavailable') {
          return offerVoice(chat, 'Видеозвонок с этим собеседником пока недоступен.')
        }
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
        if (view?.phase === 'incoming') {
          if (current && expired(current)) expire()
          else {
            if (document.hidden) quiet()
            void sound()
          }
        }
        if (document.hidden) {
          if (!current && pending && view?.phase === 'permission' && view.requestedVideo) finish()
          else {
            if (pending && current && view?.requestedVideo) patch({ requestedVideo: false })
            video?.hide()
          }
        }
        if (document.hidden && transport.current()?.session_id === sessionId) {
          hiddenSocket = connect(transport, event => {
            if (!event || event === 'call.changed') refresh()
          }, undefined, false)
        }
      }
      function leave() {
        hiddenSocket?.()
        if (current?.selected) end()
        else finish(undefined, true)
      }
      const unsubscribe = transport.subscribe?.(session => {
        if (session?.session_id !== sessionId) {
          live = false
          finish()
        }
      })
      visibility()
      const connection = network()
      connection?.addEventListener('change', updateNetwork)
      const lostFocus = () => video?.lostFocus()
      window.addEventListener('blur', lostFocus)
      document.addEventListener('visibilitychange', visibility)
      window.addEventListener('pagehide', leave)
      return () => {
        live = false
        unsubscribe?.()
        connection?.removeEventListener('change', updateNetwork)
        window.removeEventListener('blur', lostFocus)
        document.removeEventListener('visibilitychange', visibility)
        window.removeEventListener('pagehide', leave)
        leave()
      }
    },
    refresh,
    async openIncoming(id, signal, valid) {
      if (!live || signal.aborted) return
      const before = operation
      const call = await api.byId(id, signal)
      if (signal.aborted || !await valid() || !live || signal.aborted) return
      // A scoped lookup for A is never a full snapshot of the tab. In
      // particular an empty result cannot cancel B or a permission dialog.
      if (call?.call_id !== id || call.direction !== 'incoming' || call.state !== 'ringing' ||
          call.muted || expired(call)) {
        void dismissInvitation(sessionId, id)
        if (current?.call_id === id) refresh()
        return false
      }
      if (current || before !== operation || pending) return current?.call_id === id
      // A /current request started before the scoped read may be stale.
      invalidateRead()
      if (retryVoice) finish()
      ringing(call)
      refresh()
      return true
    },
    presented(id) {
      const visible = () => live && current?.call_id === id && !current.muted && !expired(current) &&
        view?.phase === 'incoming' && document.visibilityState === 'visible' && document.hasFocus()
      if (!visible() || presented === id) return
      void backgroundCalls(sessionId).then(enabled => {
        if (!enabled || !visible() || presented === id) return
        presented = id
        void dismissInvitation(sessionId, id)
        void api.presented(id).catch(() => { /* Late pushes are closed on the next poll. */ })
      })
    },
    dial: (chat, camera) => void begin(chat, camera),
    answer: camera => void begin(undefined, camera),
    audioOnly() {
      if (!retryVoice) return
      const chat = retryVoice
      finish()
      void begin(chat)
    },
    camera: enable => video?.setCamera(enable),
    flip: () => { void video?.open(true) },
    receive: (allow, request) => video?.receive(allow, request),
    quality: value => video?.setQuality(value),
    savings(value) {
      savings = value
      try { localStorage.setItem('calls.savings', value) } catch { /* In-memory only. */ }
      updateNetwork()
    },
    getSavings: () => savings,
    mobileAvailable,
    share: request => video?.share(request ?? ''),
    secure: () => {
      video?.secure()
      if (view?.remoteSource === 'screen') video?.receive(false)
      const current = document.pictureInPictureElement
      if (view?.remoteStream && current instanceof HTMLVideoElement && current.srcObject === view.remoteStream) {
        void document.exitPictureInPicture().catch(() => {})
      }
    },
    blur(enabled) {
      blurred = enabled
      try { localStorage.setItem('calls.blur', String(enabled)) } catch { /* In-memory only. */ }
      video?.blur(enabled)
    },
    getBlur: () => blurred,
    getCanBlur: blurAvailable,
    diagnostics: enabled => peer?.diagnostics(enabled),
    mute() {
      if (!local || !view) return
      for (const track of local.getAudioTracks()) track.enabled = view.muted
      patch({ muted: !view.muted })
    },
    play: () => peer?.play(),
    end: () => end(),
  }
}
