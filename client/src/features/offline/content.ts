import type { Chat, ChatList, History, Message } from '../../api/chat'
import { searchChats, searchTabResults, withSecurity } from '../conversationList.ts'
import { bytes, media } from '../media/strings.ts'

export const local = {
  refreshing: 'Обновляем…',
  offline: 'Нет соединения · Только чтение',
  missing: 'Для загрузки нужно подключение',
  older: 'Для загрузки предыдущих сообщений нужно подключение',
  retry: 'Повторить',
  forget: 'Вернуться ко входу',
  checked: (at: number) => 'Последняя проверка ' + new Date(at).toLocaleString('ru-RU', {
    day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
  }),
}

export function savedChats(list: ChatList, archive: boolean, query: string) {
  const rows = archive ? searchChats(withSecurity(list.items, undefined, true), query)
    : searchTabResults(list.items, undefined, query)
  return rows.filter((item): item is Chat => item.kind !== 'system')
}

// A newer list can replace a membership before a pending disk read finishes.
// Always use the title and visibility from that list, never a stale selection.
export function savedSelection(list: ChatList, selected?: Chat, page?: History) {
  if (!selected) return
  const chat = list.items.find(item => !item.hidden && item.chat_id === selected.chat_id &&
    item.membership_id === selected.membership_id)
  if (!chat) return
  const history = page && page.membership_id === chat.membership_id && page.items.every(row => row.chat_id === chat.chat_id)
    ? page : undefined
  return { chat, history }
}

export type PhotoSelection = { messageId: string; membershipId: string; assetId: string; revision: number }

export function savedPhoto(chat: Chat, history: History, target: PhotoSelection | undefined, revision: number) {
  if (!target || revision !== target.revision || chat.hidden ||
      chat.membership_id !== target.membershipId || history.membership_id !== target.membershipId) return
  const row = history.items.find(item => item.message_id === target.messageId)
  if (!row || row.deleted_at || row.kind !== 'photo' || row.chat_id !== chat.chat_id ||
      row.attachment?.asset_id !== target.assetId) return
  return { ...row, attachment: row.attachment }
}

export function savedAttachment(row: Message, available = false) {
  if (row.deleted_at || row.kind === 'text') return
  const file = row.attachment
  return {
    title: file ? media[row.kind] + ' · ' + file.name : media[row.kind],
    note: file ? bytes(file.size) + (available ? '' : ' · ' + local.missing) : local.missing,
  }
}
