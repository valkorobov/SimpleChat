import { createContext } from 'react'
import type { Owner } from '../../storage/types'

export const MediaOwner = createContext<{ owner: Owner; readOnly: boolean } | undefined>(undefined)
