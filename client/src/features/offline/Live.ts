import { createContext } from 'react'
import type { LiveCache } from '../../sync/offline'

export const Live = createContext<LiveCache | undefined>(undefined)
