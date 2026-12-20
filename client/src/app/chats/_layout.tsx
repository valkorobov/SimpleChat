import { Stack, usePathname } from 'expo-router'
import { useRef, useState, useSyncExternalStore } from 'react'
import { Platform, useWindowDimensions, View } from 'react-native'
import { api, type Session } from '../../api/transport'
import { Chats, ChatContext, ChatDialogHost, type ChatDialog } from '../../features/Chats'
import { useChat } from '../../sync/useChat'
import { useTheme } from '../../ui/theme'

function ChatNavigator({ session }: { session: Session }) {
  const { colors } = useTheme()
  const { width } = useWindowDimensions()
  const wide = Platform.OS === 'web' && width >= 840
  const id = usePathname().split('/')[2]
  const state = useChat(session, id)
  const [dialog, show] = useState<ChatDialog>(null)
  const positions = useRef(new Map<string, number>()).current
  return <ChatContext.Provider value={{ ...state, session, wide, positions, dialog, show }}>
    <View style={{ flex: 1, flexDirection: 'row', backgroundColor: colors.canvas }}>
      {wide && <View style={{ width: Math.min(380, Math.max(300, width * .32)), borderRightWidth: 1,
        borderColor: colors.divider }}><Chats /></View>}
      <View style={{ flex: 1 }}>
        <Stack screenOptions={{ headerShown: false, contentStyle: { backgroundColor: colors.canvas },
          animation: Platform.OS === 'web' ? 'none' : 'default' }} />
      </View>
    </View>
    <ChatDialogHost />
  </ChatContext.Provider>
}

export default function Layout() {
  const session = useSyncExternalStore(api.subscribe, api.current, () => null)
  return session ? <ChatNavigator key={session.session_id} session={session} /> : null
}
