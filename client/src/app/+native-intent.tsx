import Constants from 'expo-constants'
import { profileIntent } from '../platform/profilePath'

export function redirectSystemPath({ path }: { path: string; initial: boolean }) {
  return profileIntent(path, Constants.expoConfig?.extra?.passkeyOrigin)
}
