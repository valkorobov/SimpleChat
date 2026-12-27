import type { Driver } from './manager'

export function createDriver(_namespace: 'history' | 'drafts'): Driver {
  return { open: async () => undefined, purge: async () => {} }
}
