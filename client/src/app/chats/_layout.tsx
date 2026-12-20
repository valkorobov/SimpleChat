import { Stack, usePathname, useRouter } from 'expo-router'
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { Platform, useWindowDimensions, View } from 'react-native'
import { useSafeAreaInsets } from 'react-native-safe-area-context'
import { PhoneTitle } from '../../features/thread/PhoneHeader'
import type { Anchor } from '../../features/thread/geometry'
import { isIPhone } from '../../platform/iphone'
import { ru } from '../../ui/strings'
import { api, type Session } from '../../api/transport'
import { ChatContext, type ChatDialog } from '../../features/chatContext'
import { Chats } from '../../features/Chats'
import { ChatDialogHost } from '../../features/conversations/ChatDialogs'
import { NotificationProvider } from '../../features/notifications'
import { useChat } from '../../sync/useChat'
import { useTheme } from '../../ui/theme'

function ChatNavigator({ session }: { session: Session }) {
  const { colors, scheme, reduceMotion } = useTheme()
  const { top, bottom } = useSafeAreaInsets()
  const { width } = useWindowDimensions()
  const wide = Platform.OS === 'web' && width >= 840
  const id = usePathname().split('/')[2]
  const state = useChat(session, id)
  // A chat can disappear and reappear with the same id but a new membership.
  // Do not render a previous member's commands even for the first new frame.
  const membership = state.chat?.membership_id
  const [presentation, present] = useState<{ panel: ChatDialog; membership?: string }>({ panel: null })
  const show = useCallback((panel: ChatDialog) => {
    const scoped = panel === 'chatInfo' || panel === 'editGroup' || panel === 'invite' ||
      (panel && typeof panel === 'object' && !('eventId' in panel) && !('rowMembershipId' in panel))
    present(scoped ? { panel: membership ? panel : null, membership } : { panel })
  }, [membership])
  const expired = !!presentation.membership && presentation.membership !== membership
  const dialog = expired ? null : presentation.panel
  useEffect(() => { if (expired) show(null) }, [expired, show])
  const positions = useRef(new Map<string, Anchor>()).current
  const leaving = useRef(new Set<string>()).current
  const [accessLost, setAccessLost] = useState(false)
  const dismissNotice = useCallback(() => setAccessLost(false), [])
  const previous = useRef(state.chat)
  const router = useRouter()
  useEffect(() => {
    const old = previous.current
    previous.current = state.chat
    if (!old || old.membership_id === state.chat?.membership_id) return
    const voluntary = leaving.delete(old.membership_id)
    if (old.chat_id !== id) return
    if (state.chat) return
    setAccessLost(old.kind === 'group' && !voluntary)
    router.dismissTo('/chats')
  }, [state.chat, id, router, leaving])
  useEffect(() => {
    const active = new Set(state.chats.map(item => item.membership_id))
    for (const key of positions.keys()) if (!active.has(key)) positions.delete(key)
  }, [state.chats, positions])
  return <ChatContext.Provider value={{ ...state, session, wide, positions, dialog, show,
    leaving, accessLost, dismissNotice }}>
    <NotificationProvider>
      <View style={{ flex: 1, flexDirection: 'row', backgroundColor: colors.canvas }}>
        {wide && <View style={{ width: Math.min(380, Math.max(300, width * .32)), borderRightWidth: 1,
          borderColor: colors.divider }}><Chats /></View>}
        <View style={{ flex: 1 }}>
          <Stack screenOptions={({ route }) => {
            const list = isIPhone && route.name === 'index'
            const detail = isIPhone && route.name === '[id]' &&
              (route.params as { id?: string } | undefined)?.id !== 'security'
            return {
              headerShown: list || detail,
              title: ru.chats,
              statusBarStyle: scheme === 'dark' ? 'light' : 'dark',
              headerTintColor: colors.accent,
              headerUserInterfaceStyle: scheme,
              headerTransparent: list || detail,
              headerShadowVisible: false,
              ...(list && {
                headerLargeTitleEnabled: true,
                headerLargeTitleShadowVisible: false,
                headerLargeTitleStyle: { color: colors.text },
                headerTitleStyle: { color: colors.text },
              }),
              ...(detail && {
                headerTitle: PhoneTitle,
                headerBackButtonDisplayMode: 'minimal',
              }),
              contentStyle: list ? { backgroundColor: colors.surface }
                : isIPhone && !detail ? { backgroundColor: colors.surface, paddingTop: top, paddingBottom: bottom }
                : { backgroundColor: colors.canvas, paddingBottom: isIPhone ? bottom : 0 },
              animation: Platform.OS === 'web' || reduceMotion ? 'none' : 'default',
            }
          }} />
        </View>
      </View>
      <ChatDialogHost />
    </NotificationProvider>
  </ChatContext.Provider>
}

export default function Layout() {
  const session = useSyncExternalStore(api.subscribe, api.current, () => null)
  return session ? <ChatNavigator key={session.session_id} session={session} /> : null
}
