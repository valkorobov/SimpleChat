import AsyncStorage from '@react-native-async-storage/async-storage'
import { DarkTheme, DefaultTheme, ThemeProvider as NavigationThemeProvider } from 'expo-router'
import { StatusBar } from 'expo-status-bar'
import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState,
  type PropsWithChildren } from 'react'
import { AccessibilityInfo, Appearance, Platform, useColorScheme } from 'react-native'
import { paletteFor, type Palette } from './colors'
import { resolveScheme, restoreMode, watchNativeAccessibility, watchWebAccessibility,
  type Mode, type Scheme } from './preferences'

export type { Mode, Scheme } from './preferences'

const key = 'simplechat.theme'
const Theme = createContext<{
  colors: Palette
  mode: Mode
  scheme: Scheme
  setMode: (mode: Mode) => void
  reduceMotion: boolean
  highContrast: boolean
} | null>(null)

export function ThemeProvider({ children }: PropsWithChildren) {
  const system = useColorScheme()
  const [selected, select] = useState<Mode>()
  // Avoid starting an animation before iOS reports Reduce Motion.
  const [reduceMotion, setReduceMotion] = useState(true)
  const [highContrast, setHighContrast] = useState(false)
  const mode = selected ?? 'system'
  const scheme = resolveScheme(mode, system)
  const colors = paletteFor(scheme, highContrast)

  useEffect(() => {
    let active = true
    void AsyncStorage.getItem(key).then(stored => {
      if (active) select(current => restoreMode(current, stored))
    }).catch(() => {})
    return () => { active = false }
  }, [])

  const writes = useRef(Promise.resolve())
  const setMode = useCallback((next: Mode) => {
    select(next)
    writes.current = writes.current.then(() => AsyncStorage.setItem(key, next)).catch(() => {})
  }, [])

  useLayoutEffect(() => {
    if (Platform.OS === 'ios') return watchNativeAccessibility(AccessibilityInfo, setReduceMotion, setHighContrast)
    if (typeof window !== 'undefined' && window.matchMedia) {
      return watchWebAccessibility(query => window.matchMedia(query), setReduceMotion, setHighContrast)
    }
  }, [])

  // Appearance overrides the app's windows, including native sheets and keyboard.
  // Never feed the resolved scheme back as an override in system mode.
  useLayoutEffect(() => {
    if (Platform.OS === 'ios') Appearance.setColorScheme(mode === 'system' ? 'auto' : mode)
  }, [mode])
  useLayoutEffect(() => {
    if (Platform.OS === 'ios') return () => Appearance.setColorScheme('auto')
  }, [])

  useLayoutEffect(() => {
    if (Platform.OS !== 'web' || typeof document === 'undefined') return
    const root = document.documentElement
    root.style.colorScheme = scheme
    root.lang = 'ru'
    root.dataset.reduceMotion = String(reduceMotion)
    root.dataset.highContrast = String(highContrast)
  }, [scheme, reduceMotion, highContrast])

  const navigation = useMemo(() => ({
    ...(scheme === 'dark' ? DarkTheme : DefaultTheme),
    colors: {
      primary: colors.accent, background: colors.canvas, card: colors.surface,
      text: colors.text, border: colors.divider, notification: colors.accent,
    },
  }), [scheme, colors])
  const value = useMemo(() => ({ mode, setMode, scheme, colors, reduceMotion, highContrast }),
    [mode, setMode, scheme, colors, reduceMotion, highContrast])

  return <Theme.Provider value={value}>
    <NavigationThemeProvider value={navigation}>
      <StatusBar style={scheme === 'dark' ? 'light' : 'dark'} />
      {children}
    </NavigationThemeProvider>
  </Theme.Provider>
}

export function useTheme() {
  const context = useContext(Theme)
  if (!context) throw new Error('Missing ThemeProvider')
  return context
}

// iOS 26 draws a light symbol on a prominent button's tinted fill.
// Older versions use the tint for the symbol itself, without a fill.
export function useProminentTint() {
  const { colors, highContrast } = useTheme()
  return Platform.OS === 'ios' && parseInt(Platform.Version, 10) >= 26
    ? paletteFor('light', highContrast).accent : colors.accent
}

// Keep controls legible on a black media backdrop without changing the app's
// appearance, the system keyboard or the user's preference.
export function DarkSurface({ children }: PropsWithChildren) {
  const theme = useTheme()
  const value = useMemo(() => ({ ...theme, scheme: 'dark' as const, colors: paletteFor('dark', theme.highContrast) }), [theme])
  return <Theme.Provider value={value}>{children}</Theme.Provider>
}
