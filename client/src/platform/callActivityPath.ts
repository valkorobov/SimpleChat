const uuid = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
const identifier = new RegExp('^' + uuid + '$', 'i')
const route = new RegExp('^simplechat://call-activity/(' + uuid + ')/(open|people|leave|admission|withdraw|personal)$', 'i')

export type ActivityRoute = {
  binding: string
  action: 'open' | 'people' | 'leave' | 'admission' | 'withdraw' | 'personal'
}

export function activityRoute(path: string): ActivityRoute | undefined {
  const match = route.exec(path)
  if (!match) return
  return { binding: match[1].toLowerCase(), action: match[2].toLowerCase() as ActivityRoute['action'] }
}

export function activityKind({ action }: ActivityRoute) {
  if (action === 'admission' || action === 'withdraw') return 'admission'
  return action === 'personal' ? 'personal' : 'group'
}

export type ActivityOwner = { session: string; account: string; origin: string }
export type PendingAdmission = ActivityOwner & {
  id: string; endpoint: string; seat: string; binding: string; until: number; version: number
}

// A URL only selects a local record. Recheck the seat on the server before
// showing the lobby, even if the notification arrived a moment ago.
export function restoreAdmission(data: string | null, owner: ActivityOwner, binding: string, now: number) {
  if (!data) return
  try {
    const value: PendingAdmission = JSON.parse(data)
    if (value.binding === binding && value.origin === owner.origin && value.account === owner.account &&
      value.session === owner.session && Number.isSafeInteger(value.until) && value.until > now &&
      Number.isSafeInteger(value.version) && value.version >= 0 &&
      [value.id, value.endpoint, value.seat, binding].every(id => typeof id === 'string' && identifier.test(id))) return value
  } catch { /* An incomplete record can't be used to enter a room. */ }
}
