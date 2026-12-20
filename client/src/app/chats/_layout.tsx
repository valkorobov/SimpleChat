import { Stack, usePathname, useRouter } from 'expo-router'
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { Platform, StyleSheet, useWindowDimensions, View } from 'react-native'
import { useSafeAreaInsets } from 'react-native-safe-area-context'
import { PhoneTitle } from '../../features/thread/PhoneHeader'
import type { Anchor } from '../../features/thread/geometry'
import { isIOS, isIPad } from '../../platform/apple'
import { sidebarWidth } from '../../features/chatLayout'
import { ChatWindow } from '../../ui/tablet'
import { ChatNavigation } from '../../features/conversations/ChatNavigation'
import { ru } from '../../ui/strings'
import { api, type Session } from '../../api/transport'
import { ChatContext, type ChatDialog } from '../../features/chatContext'
import { Chats } from '../../features/Chats'
import { ChatDialogHost } from '../../features/conversations/ChatDialogs'
import { NotificationProvider } from '../../features/notifications'
import { useChat } from '../../sync/useChat'
import { useTheme } from '../../ui/theme'

const web = Platform.OS === 'web'

function ChatNavigator({ session }: { session: Session }) {
  const { colors, scheme, reduceMotion } = useTheme()
  const { top, bottom, left, right } = useSafeAreaInsets()
  const { width, fontScale } = useWindowDimensions()
  const [measured, setMeasured] = useState<number>()
  const [compact, setCompact] = useState(false)
  const [barInset, setBarInset] = useState(0)
  const available = isIPad ? measured ?? width - left - right : width
  const sidebar = sidebarWidth(isIPad ? 'ipad' : web ? 'web' : 'phone',
    available, compact, fontScale)
  const wide = sidebar > 0
  const id = usePathname().split('/')[2]
  const [hidden, setHidden] = useState(false)
  const toggleSidebar = useCallback(() => setHidden(value => !value), [])
  const [menu, setMenu] = useState<string>()
  const onMenuVisible = useCallback((key: string, open: boolean) => {
    setMenu(current => open ? key : current === key ? undefined : current)
  }, [])
  const sidebarHidden = isIPad && wide && !!id && hidden
  const detailWidth = available - (sidebarHidden ? 0 : sidebar)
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
    listWidth: sidebar || available, detailWidth, sidebarHidden, toggleSidebar, onMenuVisible, menu,
    leaving, accessLost, dismissNotice }}>
    <NotificationProvider>
      <View style={{ flex: 1, flexDirection: 'row', backgroundColor: colors.canvas, paddingTop: barInset }}
        onLayout={isIPad ? event => setMeasured(event.nativeEvent.layout.width) : undefined}>
        <ChatWindow onCompact={setCompact} onTop={setBarInset} safeBottom={bottom}>
          {web && <ChatNavigation id={id} wide={wide} />}
          {/* One web list keeps its search, archive and scroll position on Back and across 840px. */}
          {(wide || web) && <View testID="chat-sidebar" role={web ? 'navigation' : undefined}
            accessibilityLabel={web ? ru.chats : undefined} style={{ width: sidebar || '100%',
              display: sidebarHidden || (!wide && id) ? 'none' : 'flex',
              borderRightWidth: !wide ? 0 : isIPad ? StyleSheet.hairlineWidth : 1, borderColor: colors.divider }}>
            <Chats />
          </View>}
          {/* Never change the parent, key or route of an active thread when the sidebar changes. */}
          <View key="detail" role={web ? 'main' : undefined} style={{ flex: 1, minWidth: 0,
            display: web && !wide && !id ? 'none' : 'flex' }}>
            <Stack screenOptions={({ route }) => {
              const list = isIOS && !wide && route.name === 'index'
              const detail = isIOS && route.name === '[id]' &&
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
                  headerBackVisible: !wide,
                  headerBackButtonDisplayMode: 'minimal',
                }),
                ...(isIPad && wide && { gestureEnabled: false }),
                contentStyle: list ? { backgroundColor: colors.surface }
                  : isIOS && !detail ? { backgroundColor: colors.surface, paddingTop: top, paddingBottom: bottom }
                  : { backgroundColor: colors.canvas, paddingBottom: isIOS ? bottom : 0 },
                animation: wide || web || reduceMotion ? 'none' : 'default',
              }
            }} />
          </View>
        </ChatWindow>
      </View>
      <ChatDialogHost />
    </NotificationProvider>
  </ChatContext.Provider>
}

export default function Layout() {
  const session = useSyncExternalStore(api.subscribe, api.current, () => null)
  return session ? <ChatNavigator key={session.session_id} session={session} /> : null
}
