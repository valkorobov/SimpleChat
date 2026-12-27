import type { ChatCache } from './types'

const noop = async () => undefined

export const cache: ChatCache = {
  bind: noop, restore: noop, checkpoint: noop, read: noop,
  saveList: noop, saveHistory: noop, dropHistory: noop,
}
