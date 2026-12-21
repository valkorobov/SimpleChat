import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Slot } from 'expo-router'
import { WifiOff } from 'lucide-react-native'
import { useEffect, useState, useSyncExternalStore } from 'react'
import { ActivityIndicator, Alert, AppState, Platform, View } from 'react-native'
import { SafeAreaProvider, SafeAreaView } from 'react-native-safe-area-context'
import { api, ApiError } from '../api/transport'
import { isIOS } from '../platform/apple'
import { server } from '../platform/credentials'
import { Access } from '../features/Access'
import { ThemeProvider, useTheme } from '../ui/theme'
import { Center, ListRow } from '../ui/controls'
import { browserStyles } from '../ui/browserStyles'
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
  const [error, setError] = useState<'urlMissing' | 'secureStorage' | 'iosConnection' | 'offline'>()
  const [hidden, setHidden] = useState(false)
  function check() {
    setChecking(true)
    setError(undefined)
    void api.restore().catch(reason => {
      const code = reason instanceof ApiError ? reason.code : undefined
      if (code === 'api_url_missing') setError('urlMissing')
      else if (code === 'secure_storage_failed') setError('secureStorage')
      else setError(isIOS ? 'iosConnection' : 'offline')
    }).finally(() => setChecking(false))
  }
  function returnToLogin() {
    Alert.alert('Вернуться ко входу?',
      'Данные входа будут удалены с этого устройства. На недоступном сервере сессия останется активной.',
      [{ text: 'Отмена', style: 'cancel' }, { text: 'Вернуться ко входу', style: 'destructive', onPress: () => {
        setChecking(true)
        void api.forgetUnrestoredSession().then(() => setError(undefined), () => setError('secureStorage'))
          .finally(() => setChecking(false))
      } }])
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
    style.textContent = browserStyles(colors)
    document.head.appendChild(style)
    return () => style.remove()
  }, [colors])

  // The native navigation bars own their top insets, including during an interactive pop.
  const nativeStack = session && isIOS && !checking && !error
  return <SafeAreaView edges={nativeStack ? ['left', 'right'] : undefined}
    style={{ flex: 1, backgroundColor: isIOS && !session ? colors.canvas : colors.surface }}>
    <View style={{ flex: 1, backgroundColor: colors.canvas }}>
      {checking ? <ActivityIndicator style={{ flex: 1 }} color={colors.accent} />
        : error ? <>
          <Center icon={WifiOff} text={ru[error]} subtitle={server?.current()} action={{ label: ru.tryAgain, onPress: check }} />
          {!session && error === 'iosConnection' && <View style={{ alignItems: 'center' }}>
            <ListRow action label="Вернуться ко входу" onPress={returnToLogin} />
          </View>}
        </>
        : session ? <PrivateRoutes key={session.session_id} /> : <Access />}
      {hidden && <View accessibilityViewIsModal style={{ position: 'absolute', inset: 0, backgroundColor: colors.canvas }} />}
    </View>
  </SafeAreaView>
}

export default function Root() {
  return <SafeAreaProvider><ThemeProvider><SessionGate /></ThemeProvider></SafeAreaProvider>
}
