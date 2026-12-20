import AsyncStorage from '@react-native-async-storage/async-storage'
import { StatusBar } from 'expo-status-bar'
import { createContext, useContext, useEffect, useMemo, useState, type PropsWithChildren } from 'react'
import { Platform, useColorScheme } from 'react-native'
import { dark, light, type Palette } from './colors'

export type Mode = 'system' | 'light' | 'dark'
const key = 'simplechat.theme'
const Theme = createContext<{ colors: Palette; mode: Mode; setMode: (mode: Mode) => void } | null>(null)

export function ThemeProvider({ children }: PropsWithChildren) {
  const system = useColorScheme()
  const [selected, select] = useState<Mode>()
  const mode = selected ?? 'system'
  const colors = (mode === 'system' ? system : mode) === 'dark' ? dark : light
  useEffect(() => {
    void AsyncStorage.getItem(key).then(value => {
      if (value === 'dark' || value === 'light') select(old => old ?? value)
    }).catch(() => {})
  }, [])
  useEffect(() => {
    if (Platform.OS === 'web' && typeof document !== 'undefined') {
      document.documentElement.style.colorScheme = colors === dark ? 'dark' : 'light'
      document.documentElement.lang = 'ru'
    }
  }, [colors])
  const value = useMemo(() => ({
    mode, colors,
    setMode(next: Mode) {
      select(next)
      void AsyncStorage.setItem(key, next).catch(() => {})
    },
  }), [mode, colors])
  return <Theme.Provider value={value}>
    <StatusBar style={colors === dark ? 'light' : 'dark'} />
    {children}
  </Theme.Provider>
}

export function useTheme() {
  const context = useContext(Theme)
  if (!context) throw new Error('Missing ThemeProvider')
  return context
}
