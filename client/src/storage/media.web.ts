import type { mediaController } from './mediaController'
export type { MediaKey } from './mediaIndex'

const noop = async () => undefined
export const mediaCache: ReturnType<typeof mediaController> = {
  bind() {}, list() {}, history() {}, versions: noop, needsList: () => false,
  load: async (_user, _key, signal, network) => network?.(signal),
  has: async () => false, subscribe: () => () => {}, revision: () => 0,
  usage: noop, configure: noop, clear: noop,
}
