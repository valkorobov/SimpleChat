import Constants from 'expo-constants'
import * as SecureStore from 'expo-secure-store'
import { Platform } from 'react-native'
import type { Credentials } from '../api/transport/http'
import { nativeSession } from './nativeSession'
import { iosOrigin } from './origin'
import { pushPreviews } from './pushPreviews'
import { voice } from './voice'
import { callActivities, forgetAdmission } from './callActivities'
import { cache } from '../storage/cache'

const key = 'simplechat.session.v1'
const native = nativeSession(iosOrigin(process.env.EXPO_PUBLIC_API_URL, __DEV__), {
  load: () => SecureStore.getItemAsync(key),
  clearPreviews: () => pushPreviews?.clear(null),
  clearCalls: () => {
    callActivities?.clear()
    void forgetAdmission()
    voice?.clear(null)
  },
  bindCache: owner => cache.bind(owner),
  save: value => SecureStore.setItemAsync(key, value, {
    keychainAccessible: SecureStore.WHEN_UNLOCKED_THIS_DEVICE_ONLY,
  }),
})

export const server = native.server
export const credentials: Credentials = {
  ...native.credentials,
  // Generic device family only. Do not send the owner's device name or a hardware ID.
  deviceHeaders: {
    'X-Device-Name': Platform.OS === 'ios' && Platform.isPad ? 'iPad' : 'iPhone',
    'X-Device-OS': 'iOS ' + Platform.Version,
    'X-App-Version': Constants.expoConfig?.version ?? 'unknown',
  },
}
