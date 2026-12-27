import type { components } from './generated/schema'
import { sendBody, type Pending } from '../sync/outbox'
import type { Draft } from '../sync/mentions'
import { api, ApiError } from './transport'
import { validList } from '../sync/validList'
import { validSnapshot } from '../sync/validHistory'
import { isIOS } from '../platform/apple'

type Schema = components['schemas']
export type Chat = Schema['ChatResponse']
export type ChatList = Schema['ChatListResponse']
export type PresenceSnapshot = Schema['PresenceResponse']
export type ReadState = Schema['ReadResponse']
export type Message = Schema['MessageResponse']
export type Reply = NonNullable<Message['reply_to']>
export type MessageContext = Schema['MessageContextResponse']
export type History = Schema['HistoryResponse']
export type EventPage = Schema['EventPageResponse']
export type Profile = Schema['Profile']

export async function getChats(sessionId: string, signal: AbortSignal, activity = false) {
  const list = await api.request<ChatList>('/chats?include_saved=true', { sessionId, signal, activity })
  if (isIOS && !validList(list)) throw new ApiError(502, 'invalid_chat_list')
  return list
}

export function getPresence(sessionId: string, signal: AbortSignal) {
  return api.request<PresenceSnapshot>('/presence', { sessionId, signal })
}

export async function openSaved(sessionId: string) {
  const chat = await api.request<Chat>('/chats/saved', { method: 'POST', sessionId, activity: true })
  if (!validList({ items: [chat] }) || chat.kind !== 'saved') throw new ApiError(502, 'invalid_chat_list')
  return chat
}

export function openDirect(sessionId: string, accountId: string) {
  const body: Schema['OpenDirectRequest'] = { account_id: accountId }
  return api.request<Chat>('/chats/direct', { method: 'POST', sessionId, body, activity: true })
}

export async function getHistory(sessionId: string, chatId: string, before?: string, signal?: AbortSignal, activity = false) {
  const cursor = before ? '?before=' + encodeURIComponent(before) : ''
  const page = await api.request<History>(`/chats/${chatId}/messages${cursor}`, { sessionId, signal, activity })
  if (isIOS && !validSnapshot(page, chatId)) throw new ApiError(502, 'invalid_history')
  return page
}

export function getMessageContext(sessionId: string, chatId: string, messageId: string, signal: AbortSignal, activity = false) {
  return api.request<MessageContext>(`/chats/${chatId}/messages/${encodeURIComponent(messageId)}/context`, {
    sessionId, signal, activity,
  })
}

export function getEvents(sessionId: string, chatId: string, after: string, signal: AbortSignal, activity = false) {
  return api.request<EventPage>(`/chats/${chatId}/events?after=${encodeURIComponent(after)}`, {
    sessionId, signal, activity,
  })
}

export function markRead(sessionId: string, chat: Chat, seq: string, signal: AbortSignal) {
  const body: Schema['MarkReadRequest'] = { membership_id: chat.membership_id, last_read_seq: seq }
  return api.request<ReadState>(`/chats/${chat.chat_id}/read`, { method: 'PUT', sessionId, body, signal })
}

export type ForwardOrigin = Schema['ForwardOrigin']

export function forwardOrigins(sessionId: string, chat: Chat, ids: string[], signal: AbortSignal) {
  const body: Schema['OriginQuery'] = { message_ids: ids }
  return api.request<ForwardOrigin[]>(`/chats/${chat.chat_id}/forward-origins`, {
    method: 'POST', sessionId, signal, body, headers: { 'X-Membership-Id': chat.membership_id },
  })
}

export function sendMessage(sessionId: string, item: Pending, signal: AbortSignal) {
  return api.request<Message | Schema['ForwardPending']>(`/chats/${item.chatId}/messages`, {
    method: 'POST', sessionId, signal, body: sendBody(item), activity: true, headers: { 'X-Membership-Id': item.membershipId },
  })
}

export type MessageAction =
  | { kind: 'edit'; version: number; draft: Draft }
  | { kind: 'caption'; version: number; text: string }
  | { kind: 'delete' }
  | { kind: 'reaction'; emoji: string; add: boolean }

export function changeMessage(sessionId: string, chat: Chat, messageId: string, action: MessageAction, signal: AbortSignal) {
  const options = { sessionId, signal, activity: true, headers: { 'X-Membership-Id': chat.membership_id } }
  const path = '/messages/' + messageId
  if (action.kind === 'reaction') return api.request<Message>(path + '/reactions/' + action.emoji, {
    ...options, method: action.add ? 'PUT' : 'DELETE',
  })
  if (action.kind === 'delete') return api.request<Message>(path, { ...options, method: 'DELETE' })
  const body: Schema['EditCaptionBody' | 'EditBody'] = action.kind === 'caption'
    ? { expected_version: action.version, caption: action.text.trim() ? action.text : null }
    : { expected_version: action.version, text: action.draft.text, mentions: action.draft.mentions ?? [] }
  return api.request<Message>(path, { ...options, method: 'PATCH', body })
}

export function findProfile(sessionId: string, username: string, signal: AbortSignal) {
  const name = encodeURIComponent(username.trim().replace(/^@/, ''))
  return api.request<Profile>('/profiles/by-username/' + name, { sessionId, activity: true, signal })
}
