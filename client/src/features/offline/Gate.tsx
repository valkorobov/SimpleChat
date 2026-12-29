import { requireOptionalNativeModule } from 'expo'
import * as Network from 'expo-network'
import { WifiOff } from 'lucide-react-native'
import { useEffect, useMemo, useState, useSyncExternalStore, type ReactNode } from 'react'
import { Alert, AppState, View } from 'react-native'
import { SafeAreaView } from 'react-native-safe-area-context'
import { getChats } from '../../api/chat'
import { api } from '../../api/transport'
import { credentials, server } from '../../platform/credentials'
import { registrationLinks } from '../../platform/invitePath'
import { roomLinks, type RoomLink } from '../../platform/roomPath'
import { cacheOwner } from '../../platform/nativeSession'
import { cache } from '../../storage/cache'
import { drafts } from '../../storage/drafts'
import { createAccess } from '../../sync/offline'
import { Center, ListRow, Loading } from '../../ui/controls'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { Access } from '../Access'
import { GuestEntry } from '../groupCalls/GuestEntry'
import { Local } from './Local'
import { Live } from './Live'
import { MediaOwner } from './MediaOwner'

const privacy = requireOptionalNativeModule<{
  elapsedMilliseconds(): number
  privacyTicket(): Promise<number>
  reveal(ticket: number): Promise<void>
  addListener(name: 'onPrivacyCheck', listener: () => void): { remove(): void }
}>('ChatInteractions')

function createGate() {
  return createAccess({
    api, cache, position: drafts.position, origin: credentials.origin,
    savedOwner: () => credentials.exclusive(async () => {
      const session = await credentials.read()
      return cacheOwner(server?.current(), session)
    }),
    getList: (id, signal) => getChats(id, signal, true),
    clock: { wall: Date.now, elapsed: () => privacy?.elapsedMilliseconds?.() ?? performance.now() },
  })
}

export function Gate({ children }: { children: ReactNode }) {
  const { colors } = useTheme()
  const [gate] = useState(createGate)
  const state = useSyncExternalStore(gate.subscribe, gate.snapshot)
  const link = useSyncExternalStore(registrationLinks.subscribe, registrationLinks.current)
  const intent = useSyncExternalStore(roomLinks.subscribe, roomLinks.current)
  const [authenticate, setAuthenticate] = useState<RoomLink>()
  const room = intent && 'code' in intent && intent !== authenticate && intent
  useEffect(() => {
    if (!intent || state.kind === 'live') setAuthenticate(undefined)
  }, [intent, state.kind])
  useEffect(() => {
    if (link && (state.kind === 'live' || state.kind === 'local')) registrationLinks.set()
  }, [link, state.kind])
  const [ticket, setTicket] = useState<number>()
  const [hidden, setHidden] = useState(AppState.currentState === 'background')
  useEffect(() => {
    const stop = gate.mount()
    let mounted = true
    let online = true
    function activate() {
      if (!privacy?.privacyTicket) return
      void privacy.privacyTicket().then(value => {
        if (!mounted) return
        gate.check(true)
        setTicket(value)
      })
    }
    const scene = privacy?.privacyTicket && privacy.addListener('onPrivacyCheck', activate)
    const foreground = AppState.addEventListener('change', status => {
      gate.resume(status === 'active')
      setHidden(status !== 'active')
      if (status === 'active') activate()
    })
    const network = Network.addNetworkStateListener(status => {
      const next = status.isConnected !== false && status.isInternetReachable !== false
      if (!online && next && gate.snapshot().kind !== 'login') void gate.retry()
      online = next
    })
    activate()
    return () => {
      mounted = false
      scene?.remove()
      foreground.remove()
      network.remove()
      stop()
    }
  }, [gate])
  // A stale acknowledgment cannot uncover a newer deactivation. Wait until
  // the safe screen has committed before handing control back to UIKit.
  useEffect(() => {
    if (ticket === undefined || hidden) return
    const frame = requestAnimationFrame(() => { void privacy?.reveal(ticket) })
    return () => cancelAnimationFrame(frame)
  }, [ticket, hidden])

  function forget() {
    Alert.alert('Вернуться ко входу?',
      'Данные входа и сохранённая переписка будут удалены с этого устройства. На недоступном сервере сессия останется активной.',
      [{ text: 'Отмена', style: 'cancel' }, { text: 'Вернуться ко входу', style: 'destructive',
        onPress: () => { void gate.forget(state) } }])
  }

  const canForget = !api.current() && !state.refreshing
  const expired = state.kind === 'expired'
  const owner = state.kind === 'live' ? state.boot.owner : state.kind === 'local' ? state.owner : undefined
  const media = useMemo(() => owner && ({ owner, readOnly: state.kind !== 'live' }), [owner, state.kind])
  const local = state.kind === 'local' ? {
    ...state, positions: gate.positions, select: gate.select, retry: gate.retry,
    onForget: canForget ? forget : undefined, onCleared: () => gate.cleared(state.snapshot),
  } : undefined
  return <SafeAreaView edges={owner ? ['left', 'right'] : undefined}
    style={{ flex: 1, backgroundColor: colors.canvas }}>
    <View style={{ flex: 1 }} accessibilityElementsHidden={hidden}>
      <MediaOwner.Provider value={media}>
        {owner
          ? <Live.Provider key={owner.sessionId} value={state.kind === 'live' ? state.boot : undefined}>
            <Local.Provider value={local}>{children}</Local.Provider>
          </Live.Provider>
          : state.kind === 'login' && room ? <GuestEntry key={room.code} link={room}
            login={() => setAuthenticate(room)} cancel={() => roomLinks.set()} />
          : state.kind === 'login' ? <Access key={link?.id} link={link} dismissLink={() => registrationLinks.set()} />
          : expired || state.kind === 'error' ? <View style={{ flex: 1 }} testID={expired ? 'cache-expired' : undefined}>
            <Center icon={WifiOff} text={expired ? 'Подключитесь к интернету, чтобы проверить доступ' : ru[state.error]}
              subtitle={server?.current()} action={{ label: ru.tryAgain, onPress: gate.retry }} />
            {canForget && (expired || state.error === 'iosConnection') && <View style={{ alignItems: 'center' }}>
              <ListRow action label="Вернуться ко входу" onPress={forget} />
            </View>}
          </View> : <Loading text="Проверяем сессию" fill />}
      </MediaOwner.Provider>
      {hidden && <View accessibilityViewIsModal style={{ position: 'absolute', inset: 0, backgroundColor: colors.canvas }} />}
    </View>
  </SafeAreaView>
}
