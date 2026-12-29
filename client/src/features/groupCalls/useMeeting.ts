import { randomUUID } from 'expo-crypto'
import { useCallback, useEffect, useRef, useState } from 'react'
import { AppState } from 'react-native'
import { command, createRoom, hostedRoom, previewRoom, roomError, type Actor, type Grant, type Invitation,
  type Outcome, type Params, type Room, type RoomCommand } from '../../api/groupCalls'
import { ApiError } from '../../api/transport'
import { credentials } from '../../platform/credentials'
import type { Entry } from './context'

type Open = { actor: Actor; entry: Entry; revision: number; onClose: () => void }

export function useMeeting({ actor, entry, revision, onClose }: Open) {
  const [endpoint] = useState(randomUUID)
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
  }, [terminate])

  const reconcile = useCallback(async (id: string) => {
    const params = invited.current ? { code: invited.current } : {}
    const value = await command(identity, id, endpoint, 'snapshot', params, signal)
    if (!signal.aborted) accept(value)
  }, [signal, identity, endpoint, accept])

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
    void prepare().catch(reason => { if (live) fail(roomError(reason)) })
      .finally(() => { if (live) setChecking(false) })
    return () => { live = false }
  }, [initial, identity, signal, invite, reconcile, accept, reload])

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

  const act = useCallback(async (action: RoomCommand, params: Params = {}) => {
    const selected = current.current
    if (!selected || pending.current || closed.current || retired.current) return false
    if (action === 'join' || action === 'start') {
      active.current = selected.id
      if (invited.current) params = { ...params, code: invited.current }
    }
    return run(() => command(identity, selected.id, endpoint, action, params, signal), action === 'end')
  }, [identity, endpoint, signal, run])

  const id = room?.id
  const waiting = room?.status === 'waiting'
  const started = !!grant
  const approved = room?.status === 'approved'
  // Guests have no Realtime socket. While either side of a screen request
  // is awaiting a decision, refresh just this meeting at interactive speed.
  const screenRequest = !!room?.screen_id && 'guest' in identity &&
    (room.requests.length > 0 || room.screen_id === room.self_id)
  useEffect(() => {
    if (approved && !started && active.current && !ended && !busy && !error) void act('join')
  }, [act, approved, started, busy, error, ended])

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
    retry: () => retry(value => value + 1), signal, actor: identity }
}

export type MeetingState = ReturnType<typeof useMeeting>
