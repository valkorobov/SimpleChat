import { createDriver } from './driver'
import { drafts } from './drafts'
import { createCache } from './manager'
import { mediaController } from './mediaController'
import { mediaFiles } from './mediaFiles'
import type { ChatCache } from './types'

const history = createCache(createDriver('history'), mediaFiles)
export const mediaCache = mediaController(history)

export const cache: ChatCache = {
  restore: history.restore,
  read: history.read,
  checkpoint: history.checkpoint,
  async bind(owner) {
    mediaCache.bind(owner)
    await Promise.all([history.bind(owner), drafts.bind(owner)])
  },
  async saveList(owner, list, checkedAt, hints) {
    mediaCache.list(owner, list)
    await Promise.all([history.saveList(owner, list, checkedAt, hints), drafts.reconcile(owner, list)])
  },
  saveHistory(owner, chat, page, checkedAt) {
    mediaCache.history(owner, chat, page)
    return history.saveHistory(owner, chat, page, checkedAt)
  },
  dropHistory(owner, chat) {
    mediaCache.history(owner, chat)
    return history.dropHistory(owner, chat)
  },
}
