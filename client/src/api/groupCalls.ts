import { randomUUID } from 'expo-crypto'
import { api, ApiError } from './transport'
import type { Chat } from './chat'
import type { components, paths } from './generated/schema'

type Schema = components['schemas']
type Command = paths['/v1/calls/rooms/{room_id}/{action}']['post']
export type RoomConfig = Schema['GroupOptions']
export type Invitation = Schema['GroupPreview']
export type Audience = Invitation['access']
export type Outcome = Schema['GroupResult']
export type Grant = Schema['GroupTicket']
export type Room = Schema['GroupView']
export type Person = Schema['GroupPerson']
export type RoomCommand = Command['parameters']['path']['action']
export type Params = Omit<Schema['GroupCommand'], 'endpoint_id' | 'request_id'>
export type Actor = { session: string } | { guest: string }

const prefix = '/calls/rooms'

// A response can be lost after the server has already applied a command.
// Retry once with exactly the same request_id, never across sessions.
async function submit(send: () => Promise<Outcome>, signal?: AbortSignal) {
  try { return await send() }
  catch (error) {
    if (signal?.aborted || !(error instanceof ApiError && error.code === 'network_error')) throw error
    return send()
  }
}

export function roomConfig(signal: AbortSignal) {
  return api.anonymous<RoomConfig>(prefix + '/config', { signal, omitCookies: true })
}
export function hostedRoom(sessionId: string, signal: AbortSignal, chat?: Chat) {
  return api.request<Outcome>(prefix + '/current' + (chat ? '?chat_id=' + encodeURIComponent(chat.chat_id) : ''),
    { sessionId, signal })
}
export function createRoom(sessionId: string, signal: AbortSignal,
  options: Pick<Invitation, 'access' | 'media' | 'approval'>, chat?: Chat) {
  const body: Schema['CreateMeeting'] = { ...options, chat_id: chat?.chat_id,
    membership_id: chat?.membership_id, request_id: randomUUID() }
  return submit(() => api.request<Outcome>(prefix, { sessionId, method: 'POST', signal, activity: true, body }), signal)
}
export function previewRoom(code: string, signal: AbortSignal) {
  return api.anonymous<Invitation>(prefix + '/preview', {
    method: 'POST', body: { code }, signal, omitCookies: true,
  })
}
export function guestPass(code: string, name: string, signal: AbortSignal) {
  return api.anonymous<Schema['GuestKey']>(prefix + '/guest', {
    method: 'POST', body: { code, name }, signal, omitCookies: true,
  })
}
export function command(actor: Actor, id: string, endpoint: string, action: RoomCommand, params: Params,
  signal?: AbortSignal, requestId?: string) {
  const path = prefix + '/' + encodeURIComponent(id) + '/' + action
  const body: Schema['GroupCommand'] = { ...params, endpoint_id: endpoint, request_id: action === 'snapshot' ? undefined : requestId ?? randomUUID() }
  const options = { method: 'POST' as const, body, signal }
  const send = () => 'session' in actor
    ? api.request<Outcome>(path, { ...options, sessionId: actor.session, activity: action !== 'snapshot' })
    : api.anonymous<Outcome>(path, { ...options, headers: { 'X-Room-Guest': actor.guest }, omitCookies: true })
  return action === 'snapshot' ? send() : submit(send, signal)
}

const messages: Record<string, string> = {
  room_busy: 'Вы уже участвуете в другом звонке.',
  call_busy: 'Вы уже участвуете в другом звонке.',
  room_full: 'В звонке нет свободных мест. Попробуйте позже.',
  room_locked: 'Ведущий закрыл вход.',
  room_pending: 'Звонок ещё не начался.',
  room_unavailable: 'Звонок недоступен.',
  room_denied: 'Вход в звонок недоступен.',
  room_conflict: 'Состав звонка изменился. Повторите действие.',
  room_limited: 'Слишком много попыток. Попробуйте позже.',
  network_error: 'Нет связи с сервером. Проверьте подключение.',
}

export function roomError(error: unknown) {
  if (error instanceof ApiError) {
    return messages[error.code] ?? (error.status === 429 ? messages.room_limited : error.status >= 500
      ? 'Сервис звонков временно недоступен.' : messages.room_unavailable)
  }
  return 'Не удалось выполнить действие. Повторите попытку.'
}
