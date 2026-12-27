import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Stack, usePathname, useRouter, useSegments } from 'expo-router'
import { useCallback, useContext, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactNode } from 'react'
import { Local, type LocalAccess } from '../../features/offline/Local'
import { savedSelection } from '../../features/offline/content'
import { OfflineSettings } from '../../features/settings/OfflineSettings'
import { ProfileExit, type LeaveProfile } from '../../features/settings/profileExit'
import { Live } from '../../features/offline/Live'
import { Platform, StyleSheet, useWindowDimensions, View } from 'react-native'
import { useSafeAreaInsets } from 'react-native-safe-area-context'
import { PhoneTitle } from '../../features/thread/PhoneHeader'
import type { Anchor } from '../../features/thread/geometry'
import { isIOS, isIPad, isIPhone } from '../../platform/apple'
import { sidebarWidth } from '../../features/chatLayout'
import { ChatWindow } from '../../ui/tablet'
import { ChatNavigation } from '../../features/conversations/ChatNavigation'
import { ru } from '../../ui/strings'
import { api, type Session } from '../../api/transport'
import { CachedPane, ChatContext, type ChatDialog, type LocalPanel, type PaneLayout } from '../../features/chatContext'
import { Chats, ListFiltersProvider } from '../../features/Chats'
import { ChatDialogHost } from '../../features/conversations/ChatDialogs'
import { NotificationProvider } from '../../features/notifications'
import { ForwardProvider } from '../../features/forwarding/Origins'
import { CallProvider } from '../../features/calls'
import { useChat } from '../../sync/useChat'
import { useTheme } from '../../ui/theme'

const web = Platform.OS === 'web'

// A direct link to a conversation also needs a list underneath for swipe-back.
export const unstable_settings = { anchor: isIPhone ? '(tabs)' : undefined }

function ChatNavigator({ session, local }: { session: Session | null; local?: LocalAccess }) {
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
  const pathname = usePathname()
  const id = useSegments().at(-1) === '[id]' ? pathname.split('/')[2] : undefined
  const [hidden, setHidden] = useState(false)
  // Keep the open settings sheet across verification, including on iPad
  // where the settings root itself is a sheet rather than a tab.
  const [settings, setSettings] = useState<LocalPanel>(null)
  const toggleSidebar = useCallback(() => setHidden(value => !value), [])
  const sidebarHidden = isIPad && wide && !!id && hidden
  const detailWidth = available - (sidebarHidden ? 0 : sidebar)
  const layout = { wide, listWidth: sidebar || available, detailWidth, sidebarHidden, toggleSidebar }
  const screens = (
    <View role={web ? 'main' : undefined}
      style={{ flex: 1, flexDirection: 'row', backgroundColor: colors.canvas, paddingTop: barInset }}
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
        <View key="detail" {...(web && { dataSet: { sc: 'chat-detail' } })} style={{ flex: 1, minWidth: 0,
          display: web && !wide && !id ? 'none' : 'flex' }}>
          <Stack screenOptions={({ route }) => {
            const tabs = route.name === '(tabs)'
            const detail = isIOS && route.name === '[id]' &&
              (route.params as { id?: string } | undefined)?.id !== 'security'
            return {
              headerShown: detail,
              title: ru.chats,
              statusBarStyle: scheme === 'dark' ? 'light' : 'dark',
              headerTintColor: colors.text,
              headerUserInterfaceStyle: scheme,
              headerTransparent: detail,
              headerShadowVisible: false,
              ...(detail && {
                headerTitle: PhoneTitle,
                headerBackVisible: !wide,
                headerBackButtonDisplayMode: 'minimal',
              }),
              ...(isIPad && wide && { gestureEnabled: false }),
              contentStyle: {
                backgroundColor: colors.canvas,
                ...(isIOS && (!tabs || wide) && { paddingTop: detail ? 0 : top, paddingBottom: bottom }),
              },
              animation: wide || web || reduceMotion ? 'none' : 'default',
            }
          }} />
        </View>
      </ChatWindow>
    </View>
  )
  return <>
    {local ? <LocalScreens local={local} id={id} layout={layout} show={setSettings}>{screens}</LocalScreens>
      : session && <AuthenticatedRoutes key={session.session_id}>
        <LiveScreens session={session} id={id} layout={layout} closingSheet={settings}>{screens}</LiveScreens>
      </AuthenticatedRoutes>}
    {/* Keep this host mounted until UIKit finishes dismissing the read-only
        sheet. A competing presentation during dismissal gets discarded. */}
    {settings && <OfflineSettings page={settings} open={setSettings} access={local} />}
  </>
}

// Switching the data source must not replace the root router or its filters.
// Only the verified branch owns queries, subscriptions and authenticated actions.
function AuthenticatedRoutes({ children }: { children: ReactNode }) {
  const [queries] = useState(() => new QueryClient())
  useEffect(() => () => queries.clear(), [queries])
  return <QueryClientProvider client={queries}>{children}</QueryClientProvider>
}

type Screens = { layout: PaneLayout; id?: string; children: ReactNode }

function LocalScreens({ local, id, layout, children, show }: Screens & {
  local: LocalAccess; show: (panel: LocalPanel) => void
}) {
  const { snapshot, selected, select } = local
  const router = useRouter()
  const previous = useRef<string | undefined>(undefined)
  const chat = id && id === selected?.chat_id ? savedSelection(snapshot.list, selected)?.chat : undefined
  // Only an explicit selection can start a local read. A URL alone conveys
  // no authority. A completed back gesture also clears the promotion target.
  useLayoutEffect(() => {
    if (previous.current === id) return
    previous.current = id
    if (id && id === local.droppedChatId) router.dismissTo('/chats')
    else if (!chat && selected) select()
  }, [id, chat, selected, local.droppedChatId, router, select])
  return <CachedPane.Provider value={{ ...layout, local, chat, chats: snapshot.list.items,
    show,
    select(item) {
      if (item.chat_id === chat?.chat_id) return
      select(item)
      if (item.chat_id === id) return
      if (layout.wide && id) router.replace('/chats/' + item.chat_id)
      else router.push('/chats/' + item.chat_id)
    },
  }}>
    {children}
  </CachedPane.Provider>
}

function LiveScreens({ session, id, layout, children, closingSheet }: Screens & { session: Session; closingSheet: LocalPanel }) {
  const [menu, setMenu] = useState<string>()
  const onMenuVisible = useCallback((key: string, open: boolean) => {
    setMenu(current => open ? key : current === key ? undefined : current)
  }, [])
  const boot = useContext(Live)
  const router = useRouter()
  const dropped = useRef(boot?.droppedChatId)
  const invalid = !!id && dropped.current === id
  useLayoutEffect(() => {
    if (invalid) router.dismissTo('/chats')
    else dropped.current = undefined
  }, [invalid, router])
  const state = useChat(session, invalid ? undefined : id)
  // A chat can disappear and reappear with the same id but a new membership.
  // Do not render a previous member's commands even for the first new frame.
  const membership = state.chat?.membership_id
  const [presentation, present] = useState<{ panel: ChatDialog; membership?: string }>({ panel: closingSheet })
  const leaveVoice = useRef<((leave: () => void) => void) | null>(null)
  const leaveProfile = useRef<LeaveProfile | null>(null)
  const show = useCallback((panel: ChatDialog) => {
    const scoped = panel === 'chatInfo' || panel === 'editGroup' || panel === 'invite' ||
      (panel && typeof panel === 'object' && ('messageId' in panel || 'attachmentId' in panel || 'memberId' in panel))
    const open = () => present(scoped ? { panel: membership ? panel : null, membership } : { panel })
    if (leaveProfile.current && panel !== 'profile') leaveProfile.current(open)
    else open()
  }, [membership])
  const expired = !!presentation.membership && presentation.membership !== membership
  const dialog = expired ? null : presentation.panel
  useEffect(() => { if (expired) show(null) }, [expired, show])
  const positions = useRef(boot?.positions ?? new Map<string, Anchor>()).current
  const focusOnOpen = useRef<string | undefined>(undefined)
  const leaving = useRef(new Set<string>()).current
  const [accessLost, setAccessLost] = useState(false)
  const dismissNotice = useCallback(() => setAccessLost(false), [])
  const previous = useRef(state.chat)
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
  return <ChatContext.Provider value={{ ...state, ...layout, session, positions, dialog, show, focusOnOpen, leaveVoice,
    onMenuVisible, menu,
    leaving, accessLost, dismissNotice }}>
    <CallProvider>
      <NotificationProvider>
        <ForwardProvider>
          {children}
          {!closingSheet && <ProfileExit.Provider value={leaveProfile}><ChatDialogHost /></ProfileExit.Provider>}
        </ForwardProvider>
      </NotificationProvider>
    </CallProvider>
  </ChatContext.Provider>
}

export default function Layout() {
  const session = useSyncExternalStore(api.subscribe, api.current, () => null)
  const local = useContext(Local)
  if (!session && !local) return null
  const navigator = <ChatNavigator session={session} local={local} />
  return isIOS ? <ListFiltersProvider key={local?.owner.sessionId ?? session?.session_id}>
    {navigator}
  </ListFiltersProvider> : navigator
}
