import type { components } from './generated/schema'
import type { Pending } from '../sync/outbox'
import { api } from './transport'

type Schema = components['schemas']
export type Chat = Schema['ChatResponse']
export type ChatList = Schema['ChatListResponse']
export type ReadState = Schema['ReadResponse']
export type Message = Schema['MessageResponse']
export type History = Schema['HistoryResponse']
export type EventPage = Schema['EventPageResponse']
export type Profile = Schema['Profile']

export function getChats(sessionId: string, signal: AbortSignal, activity = false) {
  return api.request<ChatList>('/chats', { sessionId, signal, activity })
}

export function openDirect(sessionId: string, accountId: string) {
  const body: Schema['OpenDirectRequest'] = { account_id: accountId }
  return api.request<Chat>('/chats/direct', { method: 'POST', sessionId, body, activity: true })
}

export function getHistory(sessionId: string, chatId: string, before?: string, signal?: AbortSignal, activity = false) {
  const cursor = before ? '?before=' + encodeURIComponent(before) : ''
  return api.request<History>(`/chats/${chatId}/messages${cursor}`, { sessionId, signal, activity })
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

export function sendText(sessionId: string, item: Pending, signal: AbortSignal) {
  const body: Schema['SendTextBody'] = { client_message_id: item.id, kind: 'text', text: item.text }
  return api.request<Message>(`/chats/${item.chatId}/messages`, {
    method: 'POST', sessionId, signal, body, activity: true, headers: { 'X-Membership-Id': item.membershipId },
  })
}

export function findProfile(sessionId: string, username: string, signal: AbortSignal) {
  const name = encodeURIComponent(username.trim().replace(/^@/, ''))
  return api.request<Profile>('/profiles/by-username/' + name, { sessionId, activity: true, signal })
}
