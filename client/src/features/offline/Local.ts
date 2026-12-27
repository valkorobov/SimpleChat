import { createContext } from 'react'
import type { Chat } from '../../api/chat'
import type { AccessState } from '../../sync/offline'
import type { Anchor } from '../thread/geometry'

// The router can display the local snapshot without receiving a session,
// online commands, push registration or permission to issue queries.
export type LocalAccess = Extract<AccessState, { kind: 'local' }> & {
  positions: Map<string, Anchor>
  select: (chat?: Chat) => void
  retry: () => void
  onForget?: () => void
  onCleared: () => void
}
export const Local = createContext<LocalAccess | undefined>(undefined)
