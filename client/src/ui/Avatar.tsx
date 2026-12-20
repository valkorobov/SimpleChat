import { View, Text } from 'react-native'
import { useTheme } from './theme'
import type { Chat } from '../api/chat'
import { api } from '../api/transport'
import { PrivateImage } from '../features/media/PrivateImage'

export function Avatar({ name, size = 44, chat, accountId, revision }: {
  name: string; size?: number; chat?: Chat; accountId?: string; revision?: string | null
}) {
  const { colors } = useTheme()
  const initials = name.trim().split(/\s+/).slice(0, 2).map(part => [...part][0]).join('').toUpperCase()
  const sessionId = api.current()?.session_id
  const profile = accountId ?? chat?.peer?.account_id
  const path = profile ? `/profiles/${profile}/avatar` : `/chats/${chat?.chat_id}/avatar`
  const fallback = <Text numberOfLines={1} maxFontSizeMultiplier={1.3}
    style={{ color: colors.accent, fontWeight: '600', fontSize: Math.floor(size * .37) }}>{initials}</Text>
  return <View accessible={false} aria-hidden style={{
    width: size, height: size, borderRadius: size / 2, alignItems: 'center',
    justifyContent: 'center', backgroundColor: colors.sent,
  }}>
    {sessionId && (accountId ? revision !== null : chat?.avatar_id) ? <PrivateImage path={path} sessionId={sessionId}
      key={revision ?? chat?.avatar_id} cover style={{ width: size, height: size, borderRadius: size / 2 }}
      fallback={fallback} /> : fallback}
  </View>
}
