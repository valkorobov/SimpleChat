import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Slot } from 'expo-router'
import { WifiOff } from 'lucide-react-native'
import { useEffect, useState, useSyncExternalStore } from 'react'
import { ActivityIndicator, AppState, Platform, View } from 'react-native'
import { SafeAreaProvider, SafeAreaView } from 'react-native-safe-area-context'
import { api, ApiError } from '../api/transport'
import { isIPhone } from '../platform/iphone'
import { Access } from '../features/Access'
import { ThemeProvider, useTheme } from '../ui/theme'
import { Center } from '../ui/controls'
import { ru } from '../ui/strings'

function PrivateRoutes() {
  const [queries] = useState(() => new QueryClient())
  useEffect(() => () => queries.clear(), [queries])
  return <QueryClientProvider client={queries}><Slot /></QueryClientProvider>
}

function SessionGate() {
  const { colors } = useTheme()
  const session = useSyncExternalStore(api.subscribe, api.current, () => null)
  const [checking, setChecking] = useState(true)
  const [error, setError] = useState('')
  const [hidden, setHidden] = useState(false)
  function check() {
    setChecking(true)
    setError('')
    void api.restore().catch(reason => {
      const code = reason instanceof ApiError ? reason.code : undefined
      if (code === 'api_url_missing') setError(ru.urlMissing)
      else if (code === 'secure_storage_failed') setError(ru.secureStorage)
      else if (code === 'network_error' && __DEV__ && Platform.OS === 'ios') setError(ru.iosConnection)
      else setError(ru.offline)
    }).finally(() => setChecking(false))
  }
  useEffect(() => {
    check()
    if (Platform.OS === 'web') {
      const show = (event: PageTransitionEvent) => {
        if (event.persisted) { check(); setHidden(false) }
      }
      const hide = () => setHidden(true)
      const focus = () => { if (api.current()) void api.restore().catch(() => {}) }
      window.addEventListener('pageshow', show)
      window.addEventListener('pagehide', hide)
      window.addEventListener('focus', focus)
      return () => {
        window.removeEventListener('pageshow', show)
        window.removeEventListener('pagehide', hide)
        window.removeEventListener('focus', focus)
      }
    }
    const sub = AppState.addEventListener('change', state => setHidden(state !== 'active'))
    return () => sub.remove()
  }, [])
  useEffect(() => {
    if (Platform.OS !== 'web') return
    document.title = ru.title
    const style = document.createElement('style')
    style.textContent = `
      :not(input):not(textarea):focus-visible { outline: 2px solid ${colors.focus} !important; outline-offset: 2px }
      html[data-high-contrast="true"] :not(input):not(textarea):focus-visible { outline-width: 3px !important }
      html[data-reduce-motion="true"] * { scroll-behavior: auto !important }
    `
    document.head.appendChild(style)
    return () => style.remove()
  }, [colors])

  // The iPhone stack manages its own top inset, including during an interactive pop.
  const nativeStack = session && isIPhone && !checking && !error
  return <SafeAreaView edges={nativeStack ? ['left', 'right'] : undefined}
    style={{ flex: 1, backgroundColor: isIPhone && !session ? colors.canvas : colors.surface }}>
    <View style={{ flex: 1, backgroundColor: colors.canvas }}>
      {checking ? <ActivityIndicator style={{ flex: 1 }} color={colors.accent} />
        : error ? <Center icon={WifiOff} text={error} action={{ label: ru.tryAgain, onPress: check }} />
        : session ? <PrivateRoutes key={session.session_id} /> : <Access />}
      {hidden && <View accessibilityViewIsModal style={{ position: 'absolute', inset: 0, backgroundColor: colors.canvas }} />}
    </View>
  </SafeAreaView>
}

export default function Root() {
  return <SafeAreaProvider><ThemeProvider><SessionGate /></ThemeProvider></SafeAreaProvider>
}
