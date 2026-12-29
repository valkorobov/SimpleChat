import { WifiOff } from 'lucide-react-native'
import { Fragment, useEffect, useState, useSyncExternalStore, type ReactNode } from 'react'
import { View } from 'react-native'
import { SafeAreaView } from 'react-native-safe-area-context'
import { api } from '../../api/transport'
import { invitation } from '../../platform/invitePath'
import { roomLink } from '../../platform/roomPath'
import { GuestEntry } from '../groupCalls/GuestEntry'
import { useTheme } from '../../ui/theme'
import { Center, Loading } from '../../ui/controls'
import { browserStyles } from '../../ui/browserStyles'
import { ru } from '../../ui/strings'
import { Access } from '../Access'

function currentLink() {
  return invitation(window.location.href, window.location.origin)
}

function currentRoom() {
  return roomLink(window.location.href, window.location.origin, true)
}

export function Gate({ children }: { children: ReactNode }) {
  const { colors } = useTheme()
  const session = useSyncExternalStore(api.subscribe, api.current, () => null)
  const [link, setLink] = useState(currentLink)
  const [room, setRoom] = useState(currentRoom)
  useEffect(() => {
    if (session) { setLink(undefined); setRoom(undefined) }
  }, [session])
  function dismissLink() {
    window.history.replaceState(window.history.state, '', '/')
    setLink(undefined)
    setRoom(undefined)
  }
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
    const navigate = () => {
      setLink(api.current() ? undefined : currentLink())
      setRoom(api.current() ? undefined : currentRoom())
    }
    const show = (event: PageTransitionEvent) => {
      if (event.persisted) { navigate(); check(); setHidden(false) }
    }
    const hide = () => setHidden(true)
    const focus = () => { if (api.current()) void api.restore().catch(() => {}) }
    window.addEventListener('popstate', navigate)
    window.addEventListener('pageshow', show)
    window.addEventListener('pagehide', hide)
    window.addEventListener('focus', focus)
    return () => {
      window.removeEventListener('popstate', navigate)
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
        : session ? <Fragment key={session.session_id}>{children}</Fragment>
        : room ? <GuestEntry key={room.code} link={room} login={() => setRoom(undefined)} cancel={dismissLink} />
        : <Access key={link?.id} link={link} dismissLink={dismissLink} />}
      {hidden && <View accessibilityViewIsModal style={{ position: 'absolute', inset: 0, backgroundColor: colors.canvas }} />}
    </View>
  </SafeAreaView>
}
