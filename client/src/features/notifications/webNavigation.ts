import { useEffect, useRef } from 'react'
import { getSecurityEvent } from '../../api/security'
import { api } from '../../api/transport'
import { webStatus } from '../../api/webPush'
import { pushState } from '../../platform/browserPush'
import { decodePush } from '../../sync/push'
import { useChats, useSelectChat } from '../chatContext'

// A notification click is a one-use request from the active worker, not a
// deep link. Do not mount this listener until Gate has verified the session.
export function useWebNavigation(session: string, refresh: () => void) {
  const { show, checkPush, reloadChats } = useChats()
  const select = useSelectChat()
  const actions = useRef({ show, checkPush, reloadChats, select })
  actions.current = { show, checkPush, reloadChats, select }
  useEffect(() => {
    let workers: ServiceWorkerContainer
    try { workers = navigator.serviceWorker } catch { return }
    if (!workers) return
    let cancelled = false
    let pending: AbortController | undefined
    let latest: string | undefined
    const claim = () => {
      void workers.getRegistration('/').then(registration => {
        if (!cancelled) registration?.active?.postMessage({ type: 'push.claim' })
      }).catch(() => {})
    }
    const message = async (event: MessageEvent) => {
      const data = event.data
      if (!data || !event.source || typeof data.type !== 'string' || !data.type.startsWith('push.')) return
      const registration = await workers.getRegistration('/')
      if (cancelled || registration?.active !== event.source) return
      if (data.type === 'push.changed') return refresh()
      if (data.type === 'push.ready') return claim()
      if (data.type !== 'push.open' || typeof data.id !== 'string' || data.id === latest ||
        !Number.isSafeInteger(data.expires) || data.expires > Date.now() + 60_000) return
      latest = data.id
      pending?.abort()
      pending = new AbortController()
      const { signal } = pending
      const hint = decodePush(data.hint)
      if (!hint) return
      const current = () => !signal.aborted && Date.now() < data.expires && api.current()?.session_id === session
      const valid = async () => current() && await pushState(owner =>
        owner?.session === session && !owner.suspended && owner.pending !== 'off' &&
        owner.binding === data.hint.binding_id) && current()
      if (!await valid() || (await api.restore())?.session_id !== session || !current()) return
      const status = await webStatus(session, signal)
      if (!current() || !status.binding || status.binding.binding_id !== data.hint.binding_id) return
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
    workers.addEventListener('message', receive)
    workers.addEventListener('controllerchange', claim)
    claim()
    return () => {
      cancelled = true
      pending?.abort()
      workers.removeEventListener('message', receive)
      workers.removeEventListener('controllerchange', claim)
    }
  }, [session, refresh])
}
