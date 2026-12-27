import type { Alert as NativeAlert, AppState as NativeAppState } from 'react-native'
import { ApiError, type Transport } from '../../api/transport/http.ts'
import type { Chat } from '../../api/chat'
import type { NativeVoice } from '../../platform/voice'
import { CallAPI, callable, callError, type Calls, type CallState, type DeviceStatus, type VoipRegistration } from './model.ts'

type Platform = { Alert: Pick<typeof NativeAlert, 'alert'>; AppState: Pick<typeof NativeAppState, 'addEventListener' | 'currentState'> }

// Swift handles PushKit, CallKit, ongoing signaling and calls answered while
// locked. Losing the chat UI on backgrounding must never stop that controller.
export function nativeCalls(voice: NativeVoice, api: Transport, origin: string, sessionId: string, uuid: () => string,
  update: (state: CallState) => void, { Alert, AppState }: Platform): Calls {
  const calls = new CallAPI(api, sessionId, () => {
    const endpoint = voice.endpointId()
    if (!endpoint) throw Error('unbound')
    return endpoint
  }, uuid)
  let live = false
  let bound = false
  let device: DeviceStatus = 'checking'
  let stored: (VoipRegistration & { status: 'enabled' | 'foreground' }) | undefined
  let detached = false
  let request: AbortController | undefined
  let running = Promise.resolve()
  let busy = false
  let backgroundCount = 0
  const current = () => live && api.current()?.session_id === sessionId
  function render(notice?: string) {
    if (!current()) return
    const view = voice.snapshot()
    const call = view?.sessionId === sessionId ? view : undefined
    update({ call, device, notice: notice ?? voice.error() ?? undefined })
  }

  async function register() {
    if (!current()) return
    if (!bound) {
      await voice.bind(origin, sessionId)
      if (!current()) return
      bound = true
    }
    const registration = voice.registration()
    if (!voice.enabled() || !registration) {
      // iOS may have revoked access and discarded the binding while the
      // process was not running. Remove the stale server registration too.
      if (!detached) {
        await api.request('/notifications/voip-device', { method: 'DELETE', sessionId })
        stored = undefined
        detached = true
      }
      if (device !== 'blocked') device = 'disabled'
      render()
      return
    }
    if (stored?.device_secret !== registration.device_secret || stored.token !== registration.token) {
      detached = false
      const status = await calls.register(registration)
      if (!current()) return
      stored = { ...registration, status }
    }
    device = stored.status
    render()
  }

  function run(job: () => Promise<void>) {
    running = running.then(async () => { if (current()) await job() }).catch(() => {
      device = 'failed'
      render()
    })
    return running
  }

  function refresh() {
    if (!current()) return
    void run(register).then(async () => {
      // Only the native controller acknowledges delivery after presentation.
      if (!current() || AppState.currentState !== 'active' || !stored ||
        device === 'failed' || !voice.enabled() || voice.snapshot()) return
      request?.abort()
      const job = request = new AbortController()
      try {
        const call = await calls.current(job.signal)
        if (!current() || job.signal.aborted || voice.snapshot() || !voice.enabled()) return
        if (call?.state === 'ringing' && call.direction === 'incoming') {
          await voice.incoming(call.call_id, call.peer_name, call.muted, call.requested_media === 'video')
        }
      } catch { /* Reconcile after reconnect. PushKit remains independent. */ }
    })
  }

  function configure(enabled: boolean) {
    if (busy || !current()) return
    busy = true
    device = 'checking'
    render()
    void run(async () => {
      if (enabled) {
        if (!await voice.enable()) {
          device = 'blocked'
          render()
          return
        }
        await register()
      } else {
        request?.abort()
        await api.request('/notifications/voip-device', { method: 'DELETE', sessionId })
        if (!current()) return
        await voice.disable()
        stored = undefined
        detached = true
        device = 'disabled'
        render()
      }
    }).then(() => {
      busy = false
      if (enabled && device !== 'failed') refresh()
    })
  }

  function offerAudio(chat: Chat, message: string) {
    Alert.alert('Видео недоступно', message, [
      { text: 'Отмена', style: 'cancel' },
      { text: 'Позвонить голосом', onPress: () => void dial(chat) },
    ])
  }

  async function dial(chat: Chat, video = false) {
    if (busy || !current() || voice.snapshot() || !callable(chat)) return
    // The device can lock and unlock while POST /calls is still in flight.
    // A permission sheet may briefly make the scene inactive, which is fine.
    const started = backgroundCount
    const valid = () => current() && (!video || (started === backgroundCount && AppState.currentState !== 'background'))
    busy = true
    try {
      await running
      if (!valid()) return
      if (!voice.enabled() && !await voice.enable()) {
        device = 'blocked'
        render('Разрешите доступ к микрофону в настройках iOS.')
        return
      }
      if (!valid()) return
      await run(register)
      if (!valid() || voice.snapshot()) return
      if (!stored || device === 'failed') return render('Не удалось включить звонки. Проверьте подключение.')
      if (video) {
        const ready = await voice.prepareVideo()
        if (!valid() || voice.snapshot()) return
        if (!ready) return offerAudio(chat, 'Проверьте доступ к камере в настройках iOS.')
      }
      const call = await calls.dial(chat, video)
      if (!call?.selected) return render('Звонок недоступен.')
      try {
        if (!valid() || (video && AppState.currentState !== 'active')) {
          void calls.act(call.call_id, 'end').catch(() => {})
          return
        }
        await voice.start(call.call_id, chat.title, video && call.requested_media === 'video')
      } catch (reason) {
        void calls.act(call.call_id, 'end').catch(() => {})
        throw reason
      }
    } catch (reason) {
      if (!valid()) return
      if (video && reason instanceof ApiError && reason.code === 'call_unavailable') {
        offerAudio(chat, 'Видеозвонки пока недоступны для этого чата.')
      } else render(callError(reason))
    } finally { busy = false }
  }

  return {
    start() {
      live = true
      const events = voice.addListener('change', () => {
        if (!current()) return
        render()
        if (bound && AppState.currentState === 'active') void run(register)
      })
      const active = AppState.addEventListener('change', state => {
        if (state === 'background') backgroundCount++
        if (state !== 'active') return request?.abort()
        if (device === 'blocked') device = 'disabled'
        if (stored?.token && stored.status === 'foreground') stored = undefined
        refresh()
      })
      void run(register)
      return () => {
        live = false
        backgroundCount++
        request?.abort()
        events.remove()
        active.remove()
      }
    },
    configure, refresh,
    dial(chat, video) {
      if (voice.enabled()) void dial(chat, video)
      else Alert.alert('Включить звонки?', 'Разрешите SimpleChat использовать микрофон для разговора. Входящие звонки можно отключить в настройках уведомлений.', [
        { text: 'Отмена', style: 'cancel' }, { text: 'Позвонить', onPress: () => void dial(chat, video) },
      ])
    },
    answer: (video = false) => voice.answer(video),
    camera: enable => voice.camera(enable),
    flip: () => voice.flip(),
    receive: (allow, request) => voice.receive(allow, request),
    quality: value => voice.quality(value),
    savings: value => voice.savings(value),
    getSavings: () => voice.getSavings(),
    mobileAvailable: () => true,
    diagnostics: enabled => voice.diagnostics(enabled),
    share: request => voice.share(request ?? ''),
    secure: () => voice.secure(),
    blur: enabled => voice.blur(enabled),
    getBlur: () => voice.getBlur(),
    getCanBlur: () => voice.getCanBlur(),
    pip: enabled => voice.pip?.(enabled),
    end: () => voice.end(),
    mute: () => voice.mute(!voice.snapshot()?.muted),
    speaker: () => voice.speaker(!voice.snapshot()?.speaker),
  }
}
