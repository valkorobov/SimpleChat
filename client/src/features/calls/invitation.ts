import { ApiError } from '../../api/transport/http.ts'
import type { Calls } from './model'

type Click = {
  callId: string
  expires: number
  signal: AbortSignal
  verify(signal: AbortSignal): Promise<boolean>
  valid(): Promise<boolean>
}

export type CallNotice = { message: string; retry?(): void }

// The worker can hand off a click before ready.calls creates a controller.
// Keep only this tab's latest click in memory, scoped to its session.
export function callInvitations(report: (notice?: CallNotice) => void) {
  let actions: Calls | undefined
  let waiting: (() => void) | undefined
  let cancel: (() => void) | undefined
  let hide: ReturnType<typeof setTimeout> | undefined

  function dismiss() {
    cancel?.()
    clearTimeout(hide)
    report()
  }

  function open(click: Click) {
    dismiss()
    if (click.signal.aborted) return
    const request = new AbortController()
    const { signal } = request
    let verified = false
    let retrying = false
    const deadline = setTimeout(() => {
      if (verified) unavailable()
      else if (retrying) dismiss()
    }, Math.max(0, click.expires - Date.now()))
    cancel = () => {
      request.abort()
      clearTimeout(deadline)
      click.signal.removeEventListener('abort', dismiss)
      waiting = cancel = undefined
    }
    click.signal.addEventListener('abort', dismiss)

    function unavailable() {
      if (signal.aborted) return
      dismiss()
      report({ message: 'Вызов уже недоступен' })
      hide = setTimeout(dismiss, 6500)
    }

    async function check() {
      if (signal.aborted) return
      retrying = false
      report()
      try {
        verified = await click.verify(signal)
        if (signal.aborted) return
        if (!verified) return dismiss()
        if (Date.now() >= click.expires) return unavailable()
        if (!actions?.openIncoming) {
          waiting = check
          return
        }
        const shown = await actions.openIncoming(click.callId, signal,
          async () => await click.valid() && Date.now() < click.expires)
        if (signal.aborted) return
        if (shown === false || Date.now() >= click.expires) return unavailable()
        dismiss()
      } catch (reason) {
        if (signal.aborted) return
        if ((reason instanceof ApiError && reason.status > 0 && reason.status < 500 && reason.status !== 429) ||
            Date.now() >= click.expires) {
          if (verified) unavailable()
          else dismiss()
          return
        }
        retrying = true
        report({ message: 'Не удалось проверить вызов.', retry: () => { if (retrying) void check() } })
      }
    }
    void check()
  }

  return {
    open, dismiss,
    ready(next: Calls) {
      actions = next
      const resume = waiting
      waiting = undefined
      resume?.()
      return () => {
        actions = undefined
        dismiss()
      }
    },
  }
}
