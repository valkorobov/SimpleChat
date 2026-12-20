import Constants from 'expo-constants';
import * as SecureStore from 'expo-secure-store';
import { Platform } from 'react-native';
import { ApiError, type Credentials } from '../api/transport/http';
import { iosOrigin } from './origin';

const key = 'simplechat.session.v1';
let queue = Promise.resolve();

export const credentials: Credentials = {
  client: 'ios',
  // Generic device family only. Do not send the owner's device name or a hardware ID.
  deviceHeaders: {
    'X-Device-Name': Platform.OS === 'ios' && Platform.isPad ? 'iPad' : 'iPhone',
    'X-Device-OS': 'iOS ' + Platform.Version,
    'X-App-Version': Constants.expoConfig?.version ?? 'unknown',
  },
  origin() {
    const origin = iosOrigin(process.env.EXPO_PUBLIC_API_URL, __DEV__);
    if (!origin) throw new ApiError(0, 'api_url_missing');
    return origin;
  },
  async read() {
    try {
      const value = await SecureStore.getItemAsync(key);
      return value ? JSON.parse(value) : {};
    } catch {
      throw new ApiError(0, 'secure_storage_failed');
    }
  },
  async write(record) {
    try {
      if (!record) await SecureStore.deleteItemAsync(key);
      else await SecureStore.setItemAsync(key, JSON.stringify(record), {
        keychainAccessible: SecureStore.WHEN_UNLOCKED_THIS_DEVICE_ONLY,
      });
    } catch {
      throw new ApiError(0, 'secure_storage_failed');
    }
  },
  exclusive(action) {
    const result = queue.then(action);
    queue = result.then(() => undefined, () => undefined);
    return result;
  },
};
