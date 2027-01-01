import type { Chat } from './chat'
import type { components } from './generated/schema'
import { api } from './transport'

type Schema = components['schemas']
export type Ticket = Schema['Grant']
export type VoiceTranscription = Schema['VoiceTranscription']

export function voiceBytes(sessionId: string, membershipId: string, messageId: string, signal: AbortSignal) {
  return api.request<ArrayBuffer>(`/messages/${encodeURIComponent(messageId)}/attachment?variant=content`, {
    sessionId, signal, headers: { 'X-Membership-Id': membershipId }, binary: 'voice',
  })
}

export function transcribe(sessionId: string, membershipId: string, messageId: string, signal: AbortSignal,
  body?: Schema['TranscriptionRequest']) {
  return api.request<VoiceTranscription>(`/messages/${encodeURIComponent(messageId)}/transcription`, {
    sessionId, signal, headers: { 'X-Membership-Id': membershipId },
    ...(body && { method: 'POST', body, activity: true }),
  })
}

export function stickerPacks(sessionId: string, signal: AbortSignal) {
  return api.request<Schema['Packs']>('/sticker-packs', { sessionId, signal })
}

export function uploads(sessionId: string, chat?: Chat) {
  const headers = chat ? { 'X-Membership-Id': chat.membership_id } : undefined
  const options = { sessionId, headers }
  return {
    start(file: Omit<Schema['StartBody'], 'chat_id'>, signal: AbortSignal) {
      return api.request<Ticket>('/uploads', {
        ...options, signal, activity: true, method: 'POST', body: { ...file, chat_id: chat?.chat_id },
      })
    },
    complete(id: string, signal: AbortSignal) {
      return api.request<Schema['Upload']>(`/uploads/${id}/complete`, { ...options, signal, method: 'POST' })
    },
    get(id: string, signal: AbortSignal) {
      return api.request<Schema['Upload']>('/uploads/' + id, { ...options, signal })
    },
    cancel(id: string) {
      return api.request<void>('/uploads/' + id, { ...options, method: 'DELETE', activity: true })
    },
    avatar(asset_id: string) {
      return api.request<void>(chat ? `/chats/${chat.chat_id}/avatar` : '/me/avatar', {
        ...options, method: 'PUT', activity: true, body: { asset_id },
      })
    },
  }
}
