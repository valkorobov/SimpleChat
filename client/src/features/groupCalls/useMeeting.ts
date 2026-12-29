import { randomUUID } from 'expo-crypto'
import { useCallback, useEffect, useRef, useState } from 'react'
import { AppState, Platform } from 'react-native'
import { command, createRoom, hostedRoom, previewRoom, roomError, type Actor, type Grant, type Invitation,
  type Outcome, type Params, type Room, type RoomCommand } from '../../api/groupCalls'
import { ApiError } from '../../api/transport'
import { credentials } from '../../platform/credentials'
import type { Entry } from './context'
import type { ActivityRoute } from '../../platform/callActivityPath'
import { admissionGuard } from './admission'
import { retireAdmission, useAdmissionActivity } from './activities'

type Open = { actor: Actor; entry: Entry; revision: number; onClose: () => void; route?: ActivityRoute; activities?: boolean }

export function useMeeting({ actor, entry, revision, onClose, route, activities }: Open) {
  const [resume] = useState('id' in entry ? entry.resume : undefined)
  const [endpoint] = useState(() => resume?.endpoint ?? randomUUID())
  const [admission] = useState(() => resume?.binding ?? randomUUID().toLowerCase())
  const [binding] = useState(() => randomUUID().toLowerCase())
  const [controller] = useState(() => new AbortController())
  const { signal } = controller
  const [room, setRoom] = useState<Room | null>(null)
  const [code, setCode] = useState('link' in entry ? entry.link?.code : undefined)
  const [grant, setGrant] = useState<Grant>()
  const [error, fail] = useState('')
  const [busy, setBusy] = useState(false)
  const [checking, setChecking] = useState(true)
  const [ended, setEnded] = useState('')
  const [reload, retry] = useState(0)
  const [mini, setMini] = useState(false)
  const active = useRef<string | null>(null)
  const pending = useRef(false)
  const current = useRef(room)
  const closed = useRef(false)
  const [identity] = useState(actor)
  const retired = useRef(false)
  const [initial] = useState(entry)
  const invite = 'link' in initial ? initial.link : undefined
  const invited = useRef(invite?.code)
  const [guard] = useState(() => admissionGuard(!!resume))
  const [fresh, setFresh] = useState(!resume)
  useAdmissionActivity(!!activities && !ended && !grant, room, endpoint, admission, resume)

  useEffect(() => {
    if (Platform.OS !== 'ios') return
    const subscription = AppState.addEventListener('change', status => {
      if (status !== 'active') {
        guard.interrupt()
        setFresh(false)
      }
    })
    return () => subscription.remove()
  }, [guard])

  const terminate = useCallback((reason: string) => {
    if (closed.current || retired.current) return
    retired.current = true
    active.current = null
    setGrant(undefined)
    setMini(false)
    setEnded(reason)
  }, [])

  const accept = useCallback(({ room: value, code: next, rtc }: Outcome) => {
    if (closed.current || retired.current) return
    if (!value) return terminate('Звонок завершён.')
    if (value.status === 'rejected') return terminate('Ведущий отклонил запрос.')
    if (!current.current || value.revision >= current.current.revision) {
      const previous = current.current
      if (resume && !previous) {
        if (value.self_id !== resume.seat || !['waiting', 'approved'].includes(value.status)) {
          return terminate('Запрос на вход больше не действует.')
        }
        active.current = value.id
      }
      if (Platform.OS === 'ios' && previous && (previous.status === 'waiting' || previous.status === 'approved') &&
        (value.status === 'outside' || value.self_id !== previous.self_id)) {
        return terminate('Запрос на вход больше не действует.')
      }
      if (value.status === 'outside' && current.current?.status === 'connected') {
        return terminate('Вы больше не участвуете в звонке.')
      }
      current.current = value
      setRoom(value)
      if (!value.has_link) setCode(undefined)
      else if (next) setCode(next)
      if (value.status !== 'outside') invited.current = undefined
    }
    if (rtc && current.current?.status === 'connected') setGrant(rtc)
  }, [terminate, resume])

  const reconcile = useCallback(async (id: string) => {
    const epoch = guard.generation()
    const params = invited.current ? { code: invited.current } : {}
    const value = await command(identity, id, endpoint, 'snapshot', params, signal)
    if (!signal.aborted) {
      accept(value)
      if (guard.current(epoch, AppState.currentState === 'active')) setFresh(true)
      return retired.current ? null : current.current
    }
  }, [signal, identity, endpoint, accept, guard])

  useEffect(() => {
    if (!route || route.binding !== admission) return
    guard.interrupt()
    const id = current.current?.id
    if (id) {
      setFresh(false)
      void reconcile(id).catch(() => {})
    }
  }, [route, admission, reconcile, guard])

  useEffect(() => {
    if (ended && resume) retireAdmission(admission, resume.session)
  }, [ended, resume, admission])

  const exit = useCallback(() => {
    if (closed.current) return
    closed.current = true
    const id = active.current
    active.current = null
    controller.abort()
    if (id) void command(identity, id, endpoint, 'leave', {}).catch(() => {})
  }, [identity, controller, endpoint])
  const close = useCallback(() => { exit(); onClose() }, [exit, onClose])

  // StrictMode remounts effects synchronously while probing a new component.
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      queueMicrotask(() => { if (!mounted.current) exit() })
    }
  }, [exit])

  useEffect(() => {
    let live = true
    async function prepare() {
      fail('')
      setChecking(true)
      if (invite && invite.origin !== credentials.origin()) throw new ApiError(403, 'room_unavailable')
      if ('create' in initial && 'session' in identity) {
        const { room: existing } = await hostedRoom(identity.session, signal, initial.chat)
        if (existing && live) accept({ room: existing })
      } else if ('id' in initial) await reconcile(initial.id)
      else if (invite) {
        const { id } = await previewRoom(invite.code, signal)
        if (live) await reconcile(id)
      }
    }
    void prepare().catch(reason => {
      if (!live) return
      if (resume && reason instanceof ApiError && [401, 403, 404, 410].includes(reason.status)) {
        terminate('Запрос на вход больше не действует.')
      } else fail(roomError(reason))
    })
      .finally(() => { if (live) setChecking(false) })
    return () => { live = false }
  }, [initial, identity, signal, invite, reconcile, accept, reload, resume, terminate])

  const run = useCallback(async (task: () => Promise<Outcome>, leaving = false) => {
    if (pending.current || retired.current || closed.current) return false
    pending.current = true
    setBusy(true)
    fail('')
    try {
      const result = await task()
      if (leaving) {
        active.current = null
        close()
      } else accept(result)
      return true
    } catch (reason) {
      if (!signal.aborted) fail(roomError(reason))
      return false
    } finally {
      pending.current = false
      if (!signal.aborted) setBusy(false)
    }
  }, [accept, close, signal])

  function create(options: Pick<Invitation, 'access' | 'approval' | 'media'>) {
    if (!('create' in initial) || !('session' in identity)) return
    return run(() => createRoom(identity.session, signal, options, initial.chat))
  }

  const act = useCallback(async (action: RoomCommand, params: Params = {}, requestId?: string) => {
    const selected = current.current
    if (!selected || pending.current || closed.current || retired.current) return false
    if (action === 'join' || action === 'start') {
      if (Platform.OS === 'ios' && AppState.currentState !== 'active') return false
      if (selected.status === 'outside') guard.request()
      if (Platform.OS === 'ios' && action === 'join' && selected.status === 'approved' &&
        selected.admission_expires_at && selected.self_id) {
        params = { ...params, expected_approved_seat_id: selected.self_id }
      }
      active.current = selected.id
      if (invited.current) params = { ...params, code: invited.current }
    }
    const epoch = guard.generation()
    return run(async () => {
      const result = await command(identity, selected.id, endpoint, action, params, signal, requestId)
      if (result.rtc && Platform.OS === 'ios' && !guard.current(epoch, AppState.currentState === 'active')) {
        void command(identity, selected.id, endpoint, 'leave', {}).catch(() => {})
        terminate('Подключение прервано. Войдите в звонок ещё раз.')
      }
      return result
    }, action === 'end')
  }, [identity, endpoint, signal, run, terminate, guard])

  const id = room?.id
  const waiting = room?.status === 'waiting'
  const started = !!grant
  const approved = room?.status === 'approved'
  // Guests have no Realtime socket. While either side of a screen request
  // is awaiting a decision, refresh just this meeting at interactive speed.
  const screenRequest = !!room?.screen_id && 'guest' in identity &&
    (room.requests.length > 0 || room.screen_id === room.self_id)
  useEffect(() => {
    if (approved && guard.mayAutoJoin() && !started && active.current && !ended && !busy && !error) void act('join')
  }, [act, approved, started, busy, error, ended, guard])

  const [offline, setOffline] = useState(false)
  useEffect(() => {
    if (!id || ended || checking || signal.aborted) return
    let cancelled = false
    let timer: ReturnType<typeof setTimeout>
    let inFlight = false
    let delay = screenRequest ? 1000 : waiting ? 1500 : started ? 10000 : 8000
    const refresh = async () => {
      if (cancelled || signal.aborted || inFlight) return
      clearTimeout(timer)
      inFlight = true
      try {
        if (!pending.current) {
          await reconcile(id)
          if (!cancelled) setOffline(false)
        }
      } catch (reason) {
        if (cancelled || signal.aborted) return
        if (reason instanceof ApiError && [401, 403, 404, 410].includes(reason.status)) terminate('Звонок недоступен.')
        else setOffline(true)
      } finally {
        inFlight = false
        if (!cancelled && !signal.aborted) {
          timer = setTimeout(refresh, delay)
          if (waiting) delay = Math.min(8000, Math.round(delay * 1.5))
        }
      }
    }
    const state = AppState.addEventListener('change', status => { if (status === 'active') void refresh() })
    timer = setTimeout(refresh, revision ? 250 : delay)
    return () => { cancelled = true; clearTimeout(timer); state.remove() }
  }, [id, revision, signal, checking, ended, started, waiting, screenRequest, reconcile, terminate])

  return { room, grant, code, error, busy, checking, ended, mini, setMini, offline, act, create, close, fail,
    retry: () => retry(value => value + 1), signal, actor: identity, route, binding, admission, fresh, reconcile,
    confirmAdmission: approved && !guard.mayAutoJoin() }
}

export type MeetingState = ReturnType<typeof useMeeting>
