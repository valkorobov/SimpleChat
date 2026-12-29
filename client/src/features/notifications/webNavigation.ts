import { useEffect, useRef } from 'react'
import { getSecurityEvent } from '../../api/security'
import { api } from '../../api/transport'
import { webStatus } from '../../api/webPush'
import { pushState } from '../../platform/browserPush'
import { decodeCallPush, decodePush, decodeRoomPush } from '../../sync/push'
import { roomLinks } from '../../platform/roomPath'
import { useCallInvitations } from '../calls'
import { useChats, useSelectChat } from '../chatContext'

// A notification click is a one-use request from the active worker, not a
// deep link. Do not mount this listener until Gate has verified the session.
export function useWebNavigation(session: string, refresh: () => void) {
  const { show, checkPush, reloadChats } = useChats()
  const select = useSelectChat()
  const invitations = useCallInvitations()
  const actions = useRef({ show, checkPush, reloadChats, select })
  actions.current = { show, checkPush, reloadChats, select }
  useEffect(() => {
    let workers: ServiceWorkerContainer
    try { workers = navigator.serviceWorker } catch { return }
    if (!workers) return
    let cancelled = false
    let pending: AbortController | undefined
    let latest: string | undefined
    let order = 0
    let accepted = 0
    const claim = () => {
      void workers.getRegistration('/').then(registration => {
        if (!cancelled) registration?.active?.postMessage({ type: 'push.claim' })
      }).catch(() => {})
    }
    const message = async (event: MessageEvent) => {
      const data = event.data
      if (!data || !event.source || typeof data.type !== 'string' || !data.type.startsWith('push.')) return
      const received = ++order
      const registration = await workers.getRegistration('/')
      if (cancelled || registration?.active !== event.source) return
      if (data.type === 'push.changed') return refresh()
      if (data.type === 'push.ready') return claim()
      if (data.type !== 'push.open' || received < accepted || typeof data.id !== 'string' || data.id === latest ||
        !Number.isSafeInteger(data.expires) || data.expires <= Date.now() || data.expires > Date.now() + 60_000) return
      accepted = received
      latest = data.id
      pending?.abort()
      pending = new AbortController()
      const { signal } = pending
      const hint = decodeRoomPush(data.hint) ?? decodeCallPush(data.hint) ?? decodePush(data.hint)
      if (!hint) return
      const current = () => !signal.aborted && Date.now() < data.expires && api.current()?.session_id === session
      const valid = async () => current() && await pushState(owner =>
        owner?.session === session && !owner.suspended && !owner.manual && owner.pending !== 'off' &&
        owner.binding === data.hint.binding_id && (hint.kind === 'incoming_call'
          ? !owner.pending && owner.events?.incoming_call === true && owner.callsAvailable === true && owner.revision === hint.revision
          : owner.events?.[hint.kind === 'room' ? 'message' : hint.kind] !== false)) && current()
      if (!await valid()) return
      if (hint.kind === 'incoming_call') {
        return invitations.open({
          callId: hint.callId, expires: Math.min(hint.expires, data.expires), signal, valid,
          async verify(request) {
            if (!current() || (await api.restore())?.session_id !== session || request.aborted || !current()) return false
            const status = await webStatus(session, request)
            return status.incoming_call_available === true && status.binding?.events?.incoming_call === true &&
              status.binding.binding_id === hint.binding && status.revision === hint.revision && await valid()
          },
        })
      }
      if ((await api.restore())?.session_id !== session || !current()) return
      const status = await webStatus(session, signal)
      if (!current() || !status.binding || status.binding.binding_id !== data.hint.binding_id ||
          status.binding.events?.[hint.kind === 'room' ? 'message' : hint.kind] === false) return
      if (hint.kind === 'room') {
        if (!await valid()) return
        actions.current.show(null)
        roomLinks.set({ id: hint.id })
        return
      }
      if (hint.kind === 'security') {
        const entry = await getSecurityEvent(session, hint.eventId, signal)
        if (entry.id === hint.eventId && await valid()) actions.current.show({ eventId: hint.eventId })
      } else {
        const chat = await actions.current.checkPush(hint, signal)
        if (chat && await valid()) actions.current.select(chat)
      }
      if (current()) actions.current.reloadChats()
    }
    const receive = (event: MessageEvent) => { void message(event).catch(() => {}) }
    const cancel = () => {
      accepted = ++order
      pending?.abort()
    }
    const unsubscribe = api.subscribe(value => { if (value?.session_id !== session) cancel() })
    window.addEventListener('pagehide', cancel)
    workers.addEventListener('message', receive)
    workers.addEventListener('controllerchange', claim)
    claim()
    return () => {
      cancelled = true
      cancel()
      unsubscribe()
      window.removeEventListener('pagehide', cancel)
      workers.removeEventListener('message', receive)
      workers.removeEventListener('controllerchange', claim)
    }
  }, [session, refresh, invitations])
}
