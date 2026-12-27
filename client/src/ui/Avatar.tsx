import { Bookmark } from 'lucide-react-native'
import { useContext } from 'react'
import { View, Text } from 'react-native'
import { useTheme } from './theme'
import type { Chat } from '../api/chat'
import { api } from '../api/transport'
import { PrivateImage } from '../features/media/PrivateImage'
import { avatarKey } from '../features/media/images'
import { MediaOwner } from '../features/offline/MediaOwner'

export function SavedAvatar({ size = 44 }: { size?: number }) {
  const { colors } = useTheme()
  return <View accessible={false} aria-hidden style={{
    width: size, height: size, borderRadius: size / 2, alignItems: 'center',
    justifyContent: 'center', backgroundColor: colors.accent,
  }}>
    <Bookmark size={size * .5} color={colors.onAccent} fill={colors.onAccent} />
  </View>
}

export function Avatar({ name, size = 44, chat, accountId, revision, local }: {
  name: string; size?: number; chat?: Chat; accountId?: string; revision?: string | null; local?: boolean
}) {
  const { colors } = useTheme()
  const initials = name.trim().split(/\s+/).slice(0, 2).map(part => [...part][0]).join('').toUpperCase()
  const access = useContext(MediaOwner)
  if (chat?.kind === 'saved') return <SavedAvatar size={size} />
  const readOnly = local || access?.readOnly
  const sessionId = readOnly ? undefined : api.current()?.session_id
  const cacheKey = avatarKey(chat, accountId && access?.owner.accountId === accountId ? revision : undefined)
  const profile = accountId ?? chat?.peer?.account_id
  const path = profile ? `/profiles/${profile}/avatar` : `/chats/${chat?.chat_id}/avatar`
  const fallback = <Text numberOfLines={1} maxFontSizeMultiplier={1.3}
    style={{ color: colors.text, fontWeight: '600', fontSize: Math.floor(size * .37) }}>{initials}</Text>
  return <View accessible={false} aria-hidden style={{
    width: size, height: size, borderRadius: size / 2, alignItems: 'center',
    justifyContent: 'center', backgroundColor: colors.sent,
  }}>
    {(readOnly ? !!cacheKey : sessionId && (accountId ? revision !== null : chat?.avatar_id))
      ? <PrivateImage path={path} sessionId={sessionId} cacheKey={cacheKey}
          testID={readOnly ? 'offline-avatar-' + (chat?.avatar_id ?? revision) : undefined}
          key={revision ?? chat?.avatar_id} cover style={{ width: size, height: size, borderRadius: size / 2 }}
          fallback={fallback} /> : fallback}
  </View>
}
