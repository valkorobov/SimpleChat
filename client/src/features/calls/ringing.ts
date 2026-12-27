import { browserLock } from '../../platform/browserLock.ts'
import { pushState, type Owner } from '../../platform/browserPush.ts'

export function receivesCalls(owner: Owner | undefined, session: string) {
  return owner?.session === session && !!owner.binding && !owner.suspended && !owner.manual &&
    !owner.pending && owner.callsAvailable === true && owner.events?.incoming_call === true
}

export async function backgroundCalls(session: string) {
  try {
    return typeof Notification !== 'undefined' && Notification.permission === 'granted' &&
      await pushState(owner => receivesCalls(owner, session))
  } catch { return false }
}

export function closeInvitation(entries: Notification[], binding: string, id: string) {
  for (const entry of entries) {
    const data = entry.data
    if (data?.kind === 'incoming_call' && data.binding_id === binding && data.call_id === id) entry.close()
  }
}

export async function dismissInvitation(session: string, id: string) {
  try {
    if (!navigator.serviceWorker) return
    const binding = await pushState(owner => owner?.session === session ? owner.binding : undefined)
    if (!binding) return
    const worker = await navigator.serviceWorker.getRegistration('/')
    if (worker) closeInvitation(await worker.getNotifications(), binding, id)
  } catch { /* Notification cleanup is best effort, independent of call control. */ }
}

// Keep the lock for the lifetime of the sound. A queued tab can take over
// when the audible one hides or closes, but never after the original expiry.
export function ring(expires: number) {
  if (!window.AudioContext) return
  let stopped = false
  let release: (() => void) | undefined
  const play = async () => {
    if (stopped || Date.now() >= expires) return
    const audio = new AudioContext()
    const pulse = () => {
      if (stopped || Date.now() >= expires || audio.state !== 'running') return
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
    const timer = setInterval(pulse, 3000)
    try {
      void audio.resume().then(pulse).catch(() => {})
      await new Promise<void>(resolve => { release = resolve })
    } finally {
      clearInterval(timer)
      await audio.close().catch(() => {})
    }
  }
  void browserLock('simplechat.calls.ring', play).catch(() => {
    // Private mode may block both Web Locks and IndexedDB.
    if (!stopped && document.hasFocus?.()) return play().catch(() => {})
  })
  return () => { stopped = true; release?.() }
}
