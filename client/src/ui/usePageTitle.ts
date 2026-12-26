import { useEffect } from 'react'
import { Platform } from 'react-native'
import { ru } from './strings'

// Keep names, message previews and search terms out of tabs and browser history.
export function usePageTitle(task: string) {
  useEffect(() => {
    if (Platform.OS !== 'web') return
    document.title = task + ' · ' + ru.title
    return () => { document.title = ru.title }
  }, [task])
}
