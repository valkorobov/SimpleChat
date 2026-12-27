import { credentials } from './credentials'

export function profileLink(username: string): string {
  return credentials.origin() + '/@' + username
}
