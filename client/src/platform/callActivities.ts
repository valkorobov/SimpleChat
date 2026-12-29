import { requireOptionalNativeModule } from 'expo'
import * as SecureStore from 'expo-secure-store'
import { Platform } from 'react-native'
import { restoreAdmission, type ActivityOwner, type PendingAdmission } from './callActivityPath'

type Token = { binding: string; token: string }
type Listener = { remove(): void }
type Native = {
  configure(group: boolean, personal: boolean, admission: boolean): Promise<boolean>
  clear(): void
  current(): Promise<{ binding: string; kind: 'admission' | 'personal' | 'group' } | null>
  waiting(binding: string, approved: boolean, expiresAt: number): Promise<boolean>
  endWaiting(binding: string): void
  token(binding: string): Promise<Token | null>
  addListener(event: 'token', callback: (token: Token) => void): Listener
  addListener(event: 'dismissed', callback: (data: { binding: string }) => void): Listener
}

export const callActivities = Platform.OS === 'ios'
  ? requireOptionalNativeModule<Native>('SimpleChatCallActivities') : null

// Exactly one active request. Serialize cleanup with writes so retiring a
// previous admission cannot delete a new binding on the same device.
const key = 'simplechat.call-admission.v1'
let tail = Promise.resolve()
function exclusive<T>(job: () => Promise<T>) {
  const next = tail.then(job)
  tail = next.then(() => {}, () => {})
  return next
}

export function saveAdmission(record: PendingAdmission) {
  return exclusive(() => SecureStore.setItemAsync(key, JSON.stringify(record), {
    keychainAccessible: SecureStore.WHEN_UNLOCKED_THIS_DEVICE_ONLY,
  }))
}

export function readAdmission(owner: ActivityOwner, binding: string) {
  return exclusive(async () => restoreAdmission(await SecureStore.getItemAsync(key), owner, binding, Date.now()))
}

// Cleanup may have been interrupted by process termination or a locked keychain.
export function pruneAdmission(owner: ActivityOwner) {
  return exclusive(async () => {
    const data = await SecureStore.getItemAsync(key)
    if (!data) return
    let binding: string | undefined
    try { binding = JSON.parse(data)?.binding } catch { /* Discard malformed records. */ }
    if (!binding || !restoreAdmission(data, owner, binding, Date.now())) await SecureStore.deleteItemAsync(key)
  }).catch(() => {})
}

export function forgetAdmission(binding?: string) {
  return exclusive(async () => {
    if (binding) {
      const data = await SecureStore.getItemAsync(key)
      if (!data || JSON.parse(data).binding !== binding) return
    }
    await SecureStore.deleteItemAsync(key)
  }).catch(() => {})
}
