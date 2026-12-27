import type { Chat, ChatList, History } from '../api/chat'

export const CACHE_TTL = 24 * 60 * 60 * 1000

export type Owner = Readonly<{ origin: string; accountId: string; sessionId: string }>
export type ListSnapshot = { list: ChatList; checkedAt: number }
export type SavedHistory = { history: History; checkedAt: number; refreshHeaders?: boolean }

export interface ChatCache {
  bind(owner: Owner | null): Promise<void>
  restore(owner: Owner, now: number): Promise<ListSnapshot | 'expired' | undefined>
  checkpoint(owner: Owner, now: number, lock?: boolean): Promise<void>
  // An expired history is still a valid starting point for an online catch-up.
  // Rendering it requires checking both deadlines.
  read(owner: Owner, chat: Chat): Promise<SavedHistory | undefined>
  saveList(owner: Owner, list: ChatList, checkedAt: number, hints: ReadonlyMap<string, string>): Promise<void>
  saveHistory(owner: Owner, chat: Chat, history: History, checkedAt?: number): Promise<void>
  dropHistory(owner: Owner, chat: Chat): Promise<void>
}
