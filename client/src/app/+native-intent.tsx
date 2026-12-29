import Constants from 'expo-constants'
import { invitation, registrationLinks } from '../platform/invitePath'
import { profileIntent } from '../platform/profilePath'
import { roomLink, roomLinks } from '../platform/roomPath'

export function redirectSystemPath({ path }: { path: string; initial: boolean }) {
  const origin = Constants.expoConfig?.extra?.passkeyOrigin
  const room = roomLink(path, origin)
  if (room || path.includes('/call/')) {
    roomLinks.set(room)
    registrationLinks.set()
    return room ? '/chats' : '/'
  }
  if (path.includes('/invite/')) roomLinks.set()
  const link = invitation(path, origin)
  registrationLinks.set(link)
  if (path.includes('/invite/')) return link ? '/invite/' + link.id : '/'
  return profileIntent(path, origin)
}
