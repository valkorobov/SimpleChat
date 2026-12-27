import type { ChatDialog } from '../chatContext'

const panels = ['settings', 'profile', 'appearance', 'storage', 'notifications', 'devices', 'journal', 'factors',
  'recovery', 'emergency', 'blocked', 'serviceInvites'] as const
export type SettingsPanel = typeof panels[number] | { eventId: number }
export type SecuritySection = 'loginKeys' | 'trusted'
export type SettingsPage = SettingsPanel | SecuritySection

export function isSettingsPanel(page: ChatDialog): page is SettingsPanel {
  return typeof page === 'string' ? panels.some(key => page === key) : !!page && 'eventId' in page
}

export function pageKey(page: SettingsPage) {
  return typeof page === 'string' ? page : 'event-' + page.eventId
}

// A journal detail can open devices directly. Back should return to that event.
// Reopening a parent (e.g. finishing an emergency review) pops to it.
export function openPage(stack: SettingsPage[], page: SettingsPage): SettingsPage[] {
  const match = stack.findIndex(entry => pageKey(entry) === pageKey(page))
  if (match < 0) return [...stack, page]
  return match === stack.length - 1 ? stack : stack.slice(0, match + 1)
}
