import { CryptoDigestAlgorithm, digestStringAsync } from 'expo-crypto'
import * as SecureStore from 'expo-secure-store'
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import { AppState } from 'react-native'
import { admissionTokens } from './admission'
import { api } from '../../api/transport'
import type { Room } from '../../api/groupCalls'
import type { components } from '../../api/generated/schema'
import { credentials } from '../../platform/credentials'
import { callActivities, forgetAdmission, pruneAdmission, saveAdmission } from '../../platform/callActivities'
import type { ActivityOwner, PendingAdmission } from '../../platform/callActivityPath'

export const personalPilot = process.env.EXPO_PUBLIC_CALL_ACTIVITY_PERSONAL === '1'
type Preferences = { group: boolean; personal: boolean; admission: boolean }
const disabled: Preferences = { group: false, personal: false, admission: false }

export function useActivitySettings(session: string, account: string) {
  const owner = useMemo(() => ({ session, account, origin: credentials.origin() }), [session, account])
  const [values, set] = useState<Preferences>()
  const [available, report] = useState(false)
  const [busy, saving] = useState(false)
  const [error, fail] = useState(false)
  const key = useRef('')
  const configure = useCallback(async (value: Preferences) => {
    if (!callActivities || api.current()?.session_id !== session) return
    const enabled = await callActivities.configure(value.group, value.personal && personalPilot, value.admission)
    if (api.current()?.session_id !== session) return
    report(enabled)
    set(value)
  }, [session])

  useEffect(() => {
    if (!callActivities) return
    let active = true
    async function load() {
      const digest = await digestStringAsync(CryptoDigestAlgorithm.SHA256, owner.origin + '/' + owner.account)
      const name = 'simplechat.activities.' + digest
      const raw = await SecureStore.getItemAsync(name)
      if (!active) return
      void pruneAdmission(owner)
      key.current = name
      const prefs = raw ? JSON.parse(raw) : disabled
      await configure({ group: prefs.group === true, personal: prefs.personal === true, admission: prefs.admission === true })
      if (active) fail(false)
    }
    const refresh = () => { void load().catch(() => { if (active) fail(true) }) }
    refresh()
    const listener = AppState.addEventListener('change', state => { if (state === 'active') refresh() })
    return () => { active = false; listener.remove() }
  }, [owner, configure])

  async function change(option: keyof Preferences, on: boolean) {
    if (!key.current || busy || !values) return
    saving(true)
    fail(false)
    try {
      const next = { ...values, [option]: on }
      await SecureStore.setItemAsync(key.current, JSON.stringify(next), {
        keychainAccessible: SecureStore.WHEN_UNLOCKED_THIS_DEVICE_ONLY,
      })
      await configure(next)
    } catch { fail(true) }
    finally { saving(false) }
  }
  return { owner, values, available, busy, error, change }
}

export const ActivitySettings = createContext<ReturnType<typeof useActivitySettings> | null>(null)

const endpointPath = (binding: string) => '/notifications/call-activities/' + binding

export function retireAdmission(binding: string, sessionId: string) {
  callActivities?.endWaiting(binding)
  void forgetAdmission(binding)
  void api.request(endpointPath(binding), { method: 'DELETE', sessionId }).catch(() => {})
}

// Keep registration separate from room polling. Only a token change (or a
// failed upload) needs another PUT. No access tokens are stored in the widget.
function trackAdmission(owner: ActivityOwner, binding: string, id: string, seat: string, endpoint: string,
  initialVersion: number) {
  const native = callActivities!
  const controller = new AbortController()
  const { signal } = controller
  let version = initialVersion
  let tokenRevision = 0
  let expiresAt = 0
  let isApproved = false
  const persist = () => saveAdmission({ ...owner, id, seat, endpoint, binding, version,
    // Approving just before the waiting deadline grants up to 30 additional seconds.
    until: (expiresAt + (isApproved ? 0 : 30)) * 1000 }).catch(() => {})
  const register = admissionTokens(initialVersion, signal, async (token, sequence) => {
    version = sequence
    // Keychain may be locked by the time ActivityKit issues a token. The
    // live session can still register it. Resume saves the version again.
    void persist()
    const body: components['schemas']['CallActivityRegistration'] = {
      room_id: id, endpoint_id: endpoint, seat_id: seat, token, version,
    }
    await api.request(endpointPath(binding), { method: 'PUT', sessionId: owner.session, body, signal })
  })
  const sync = async () => {
    if (signal.aborted || expiresAt <= Date.now() / 1000) return
    void persist()
    if (signal.aborted || !await native.waiting(binding, isApproved, expiresAt)) return
    const reading = ++tokenRevision
    const token = await native.token(binding)
    if (reading === tokenRevision && token?.binding === binding && !signal.aborted) await register(token.token)
  }
  const stopped = native.addListener('dismissed', data => { if (data.binding === binding) close() })
  const rotated = native.addListener('token', data => {
    if (data.binding !== binding) return
    tokenRevision++ // An in-flight token() read may still resolve with the previous token.
    void register(data.token)
  })
  const foreground = AppState.addEventListener('change', state => {
    if (state === 'active') void sync().catch(() => {})
  })
  function close() {
    if (signal.aborted) return
    controller.abort()
    stopped.remove()
    rotated.remove()
    foreground.remove()
    retireAdmission(binding, owner.session)
  }
  async function update(approved: boolean, expires: number) {
    isApproved = approved
    expiresAt = expires
    await sync()
  }
  return { close, update }
}

export function useAdmissionActivity(enabled: boolean, room: Room | null, endpoint: string, binding: string,
  resume?: PendingAdmission) {
  const settings = useContext(ActivitySettings)
  const owner = settings?.owner
  const active = enabled && !!room?.admission_expires_at && settings?.available && settings.values?.admission &&
    (room?.status === 'waiting' || room?.status === 'approved')
  const seat = active && room?.self_id
  const id = room?.id
  const approved = room?.status === 'approved'
  const expires = room?.admission_expires_at ? Math.floor(Date.parse(room.admission_expires_at) / 1000) : 0
  const tracker = useRef<ReturnType<typeof trackAdmission> | null>(null)
  useEffect(() => {
    if (!owner || !callActivities || !seat || !id) return
    const tracking = trackAdmission(owner, binding, id, seat, endpoint, resume?.version ?? 0)
    tracker.current = tracking
    return () => { tracker.current = null; tracking.close() }
  }, [seat, id, binding, endpoint, owner, resume])
  useEffect(() => {
    if (seat && expires > Date.now() / 1000) void tracker.current?.update(approved, expires).catch(() => {})
  }, [seat, approved, expires])
}
