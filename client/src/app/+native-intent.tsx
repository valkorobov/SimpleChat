import Constants from 'expo-constants'
import { invitation, registrationLinks } from '../platform/invitePath'
import { profileIntent } from '../platform/profilePath'

export function redirectSystemPath({ path }: { path: string; initial: boolean }) {
  const origin = Constants.expoConfig?.extra?.passkeyOrigin
  const link = invitation(path, origin)
  registrationLinks.set(link)
  if (path.includes('/invite/')) return link ? '/invite/' + link.id : '/'
  return profileIntent(path, origin)
}
