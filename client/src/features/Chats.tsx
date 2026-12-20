import { useIsFocused } from 'expo-router'
import { Archive, MessageCircle, Search } from 'lucide-react-native'
import { useMemo, useState } from 'react'
import { ActivityIndicator, FlatList, Pressable, View } from 'react-native'
import { isIPhone } from '../platform/iphone'
import { AppText, Center } from '../ui/controls'
import { space } from '../ui/metrics'
import { ru } from '../ui/strings'
import { useTheme } from '../ui/theme'
import { useChats, useSelectChat } from './chatContext'
import { searchChats, withSecurity } from './conversationList'
import { ConversationRow, SecurityRow } from './conversations/ConversationRow'
import { ListHeader, ListNotices } from './conversations/Header'
import { ProfileButton } from './conversations/Profile'
import { groups } from './groups/strings'
import { useSecurityPreview } from './security/queries'

export function Chats() {
  const { colors } = useTheme()
  const focused = useIsFocused()
  const { chats, chat, session, loadingChats, chatsError, reloadChats, show, securitySelected } = useChats()
  const [archive, setArchive] = useState(false)
  const [query, setQuery] = useState('')
  const { latest, unreadCount } = useSecurityPreview()
  const select = useSelectChat()
  const accountId = session.profile.account_id
  const conversations = useMemo(() => withSecurity(chats, latest?.created_at, archive),
    [chats, latest?.created_at, archive])
  const rows = useMemo(() => searchChats(conversations, query), [conversations, query])
  const searching = !!query.trim()
  const header = <ListHeader archive={archive} back={() => setArchive(false)} onSearch={setQuery} />
  const notices = <ListNotices showLinks={!archive && !searching} openArchive={() => setArchive(true)} />

  const list = <FlatList key={archive ? 'archive' : 'chats'} data={rows}
    contentInsetAdjustmentBehavior={isIPhone ? 'automatic' : 'never'}
    keyboardDismissMode="on-drag" keyboardShouldPersistTaps="handled"
    // The native large title uses a negative scroll offset. RN otherwise clamps it
    // to zero when the keyboard appears or disappears, covering the first results.
    scrollToOverflowEnabled={isIPhone}
    automaticallyAdjustKeyboardInsets={isIPhone && focused}
    contentContainerStyle={{ flexGrow: 1, paddingVertical: isIPhone ? 0 : space.sm }}
    keyExtractor={item => item.kind === 'system' ? 'security:' + accountId : item.membership_id}
    renderItem={({ item }) => item.kind === 'system'
      ? latest && <SecurityRow latest={latest} unread={unreadCount} selected={securitySelected} select={select} />
      : <ConversationRow item={item} accountId={accountId} selected={chat?.membership_id === item.membership_id}
          select={select} />}
    ListHeaderComponent={<>
      {isIPhone && notices}
      {!!chatsError && rows.length > 0 && <Pressable onPress={reloadChats} accessibilityRole="button">
        <AppText style={{ padding: space.lg }} tone="danger">{chatsError} · {ru.tryAgain}</AppText>
      </Pressable>}
    </>}
    ListEmptyComponent={loadingChats ? <ActivityIndicator style={{ flex: 1 }} color={colors.accent} />
      : chatsError ? <Center text={chatsError} action={{ label: ru.tryAgain, onPress: reloadChats }} />
      : searching ? <Center icon={Search} symbol="magnifyingglass" text={ru.noMatches} subtitle={ru.searchHint} />
      : archive ? <Center icon={Archive} symbol="archivebox" text={groups.archiveEmpty} />
      : <Center icon={MessageCircle} symbol="bubble.left.and.bubble.right" text={ru.noChats} subtitle={ru.start}
          action={{ label: ru.findPerson, icon: Search, symbol: 'magnifyingglass', onPress: () => show('write') }} />} />

  // The native stack finds its scroll view through the screen's first child.
  if (isIPhone) return <>{list}{header}</>
  return <View style={{ flex: 1, backgroundColor: colors.surface }}>
    {header}{notices}{list}<ProfileButton />
  </View>
}
