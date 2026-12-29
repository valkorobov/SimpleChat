import type { Chat } from '../api/chat'

export type PushPermission = 'ask' | 'blocked' | 'allowed'

// The system prompt can itself cause a foreground event. Consume the
// automatic attempt before presenting it; keep an explicit retry available.
export function pushPermissionCheck(read: () => Promise<PushPermission>, request: () => Promise<PushPermission>,
  isActive: () => boolean) {
  let prompted = false
  return async (manual = false): Promise<PushPermission> => {
    const state = await read()
    if (state !== 'ask' || !isActive() || (prompted && !manual)) return state
    prompted = true
    return request()
  }
}

export type ChatHint = { kind: 'message' | 'membership'; chatId: string; membershipId: string }
type Hint = ChatHint | { kind: 'security'; eventId: number }
const uuid = (id: unknown): id is string => typeof id === 'string' &&
  /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(id)

export function decodeRoomPush(value: unknown) {
  if (!value || typeof value !== 'object') return null
  const { kind, room_id } = value as Record<string, unknown>
  return kind === 'room' && uuid(room_id) ? { kind, id: room_id } as const : null
}

// Web only. A late click can still explain why the invitation is gone.
// Only the server snapshot may supply a name or the available answers.
export function decodeCallPush(value: unknown) {
  if (!value || typeof value !== 'object') return null
  const { kind, binding_id, call_id, expires_at, revision } = value as Record<string, unknown>
  if (kind !== 'incoming_call' || !uuid(binding_id) || !uuid(call_id) ||
      typeof revision !== 'string' || !revision || typeof expires_at !== 'string' ||
      !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$/.test(expires_at)) return null
  const expires = Date.parse(expires_at)
  if (!Number.isFinite(expires)) return null
  return { kind, binding: binding_id, callId: call_id, revision, expires } as const
}

// A push can only suggest a read. Never forward a URL or a command from it.
export function decodePush(value: unknown): Hint | null {
  if (!value || typeof value !== 'object') return null
  const data = value as Record<string, unknown>
  const eventId = data.event_id
  if (data.kind === 'security' && typeof eventId === 'number' && Number.isSafeInteger(eventId) && eventId > 0) {
    return { kind: 'security', eventId }
  }
  if ((data.kind === 'message' || data.kind === 'membership') && uuid(data.chat_id) && uuid(data.membership_id)) {
    return { kind: data.kind, chatId: data.chat_id, membershipId: data.membership_id }
  }
  return null
}

export function canOpenPush(hint: ChatHint,
  chats: Pick<Chat, 'kind' | 'chat_id' | 'membership_id' | 'hidden' | 'muted' | 'blocked'>[]) {
  return chats.some(chat => chat.kind !== 'saved' && chat.chat_id === hint.chatId && chat.membership_id === hint.membershipId &&
    (hint.kind === 'message' || chat.kind === 'group') &&
    !chat.hidden && !chat.muted && !chat.blocked)
}
