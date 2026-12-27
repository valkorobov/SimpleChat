import type { Chat, Message } from '../../api/chat'
import type { ImageBytes } from '../../api/transport/http'
import type { mediaCache, MediaKey } from '../../storage/media'
import type { Owner } from '../../storage/types'

export function previewSize(width: number, file: NonNullable<Message['attachment']>, ios: boolean) {
  const size = ios ? Math.min(320, Math.floor((width - 24) * .82) - 26)
    : Math.max(100, Math.min(280, Math.floor(width * .65) - 48))
  const ratio = file.height && file.width ? Math.max(.5, Math.min(1.25, file.height / file.width)) : .72
  return { width: size, height: size * ratio }
}

export function avatarKey(chat?: Chat, ownAvatarId?: string | null): MediaKey | undefined {
  const avatarId = chat ? chat.avatar_id : ownAvatarId
  if (!avatarId) return
  return { kind: 'avatar', chatId: chat?.chat_id ?? '', membershipId: chat?.membership_id ?? '', avatarId }
}

export function attachmentKey(row: Message, chat: Chat | undefined, kind: 'preview' | 'photo'): MediaKey | undefined {
  if (!chat || row.chat_id !== chat.chat_id || row.deleted_at || !row.attachment ||
    (row.kind !== 'photo' && row.kind !== 'video')) return
  if (kind === 'photo' ? row.kind !== 'photo' : !row.attachment.has_preview) return
  return { kind, chatId: row.chat_id, membershipId: chat.membership_id,
    messageId: row.message_id, assetId: row.attachment.asset_id }
}

type Access = { owner: Owner; readOnly: boolean }
type Network = { sessionId: string; fetch: (signal: AbortSignal) => Promise<ImageBytes> }

// Even after the token refresh succeeds, a reader has no network capability.
// The waiting thread is also local-only while its participation is verified.
export async function resolveImage(cache: Pick<typeof mediaCache, 'load'>, access: Access | undefined,
  key: MediaKey | undefined, signal: AbortSignal, network?: Network) {
  if (signal.aborted || (access && network && network.sessionId !== access.owner.sessionId)) return
  const fetch = access?.readOnly ? undefined : network?.fetch
  if (key && access) return cache.load(access.owner, key, signal, fetch)
  return fetch?.(signal)
}
