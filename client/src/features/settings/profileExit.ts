import { createContext, useContext, useLayoutEffect, useState, type RefObject } from 'react'
import { Platform } from 'react-native'
import { useSheetForm } from '../../ui/Sheet'

export type LeaveProfile = (leave: () => void) => void
export const ProfileExit = createContext<RefObject<LeaveProfile | null> | null>(null)

// Native sheets already intercept the back gesture and interactive dismissal.
// On Web route every dialog change (including popstate) through one prompt.
export function useProfileExit(dirty: boolean) {
  const blocker = useContext(ProfileExit)
  const [leaving, confirm] = useState<() => void>()
  useSheetForm({ dirty, disabled: true })
  useLayoutEffect(() => {
    if (!dirty || !blocker || Platform.OS !== 'web') return
    blocker.current = leave => confirm(() => leave)
    const unload = (event: BeforeUnloadEvent) => {
      event.preventDefault()
      event.returnValue = true
    }
    window.addEventListener('beforeunload', unload)
    return () => {
      blocker.current = null
      window.removeEventListener('beforeunload', unload)
    }
  }, [blocker, dirty])
  return { leaving, stay: () => confirm(undefined) }
}
