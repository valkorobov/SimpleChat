import type { DraftStore } from './draftsStore'

const noop = async () => undefined

export const drafts: DraftStore = {
  bind: noop, reconcile: noop, read: noop, save: async () => false, position: noop, move: noop,
}
