import { WifiOff } from 'lucide-react-native'
import { Fragment, useEffect, useState, useSyncExternalStore, type ReactNode } from 'react'
import { View } from 'react-native'
import { SafeAreaView } from 'react-native-safe-area-context'
import { api } from '../../api/transport'
import { useTheme } from '../../ui/theme'
import { Center, Loading } from '../../ui/controls'
import { browserStyles } from '../../ui/browserStyles'
import { ru } from '../../ui/strings'
import { Access } from '../Access'

export function Gate({ children }: { children: ReactNode }) {
  const { colors } = useTheme()
  const session = useSyncExternalStore(api.subscribe, api.current, () => null)
  const [checking, setChecking] = useState(true)
  const [error, setError] = useState(false)
  const [hidden, setHidden] = useState(false)
  function check() {
    setChecking(true)
    setError(false)
    void api.restore().catch(() => setError(true)).finally(() => setChecking(false))
  }
  useEffect(() => {
    check()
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
  }, [])
  useEffect(() => {
    const style = document.createElement('style')
    style.textContent = browserStyles(colors)
    document.head.appendChild(style)
    return () => style.remove()
  }, [colors])

  return <SafeAreaView style={{ flex: 1, backgroundColor: colors.canvas }}>
    <View style={{ flex: 1, backgroundColor: colors.canvas }}>
      {checking ? <Loading text="Проверяем сессию" fill />
        : error ? <Center icon={WifiOff} text={ru.offline} action={{ label: ru.tryAgain, onPress: check }} />
        : session ? <Fragment key={session.session_id}>{children}</Fragment> : <Access />}
      {hidden && <View accessibilityViewIsModal style={{ position: 'absolute', inset: 0, backgroundColor: colors.canvas }} />}
    </View>
  </SafeAreaView>
}
