import { useIsFocused } from 'expo-router'
import { Archive, CircleX, MessageCircle, Search } from 'lucide-react-native'
import { useMemo, useRef, useState, type ComponentRef } from 'react'
import { ActivityIndicator, FlatList, Platform, Pressable, View, type TextInput } from 'react-native'
import { isIOS } from '../platform/apple'
import { AppText, Center, Field, IconButton } from '../ui/controls'
import { space } from '../ui/metrics'
import { ru } from '../ui/strings'
import { useKeyboardInset } from '../ui/tablet'
import { useTheme } from '../ui/theme'
import { useChats, useSelectChat } from './chatContext'
import { searchChats, withSecurity } from './conversationList'
import { ConversationRow, SecurityRow } from './conversations/ConversationRow'
import { ListHeader, ListNotices, Sidebar } from './conversations/Header'
import { groups } from './groups/strings'
import { useSecurityPreview } from './security/queries'

export function Chats() {
  const { colors } = useTheme()
  const focused = useIsFocused()
  const { chats, chat, session, loadingChats, chatsError, reloadChats, show, securitySelected, wide } = useChats()
  const keyboardInset = useKeyboardInset()
  const [archive, setArchive] = useState(false)
  const [query, setQuery] = useState('')
  const search = useRef<ComponentRef<typeof TextInput>>(null)
  const { latest, unreadCount } = useSecurityPreview()
  const select = useSelectChat()
  const accountId = session.profile.account_id
  const conversations = useMemo(() => withSecurity(chats, latest?.created_at, archive),
    [chats, latest?.created_at, archive])
  const rows = useMemo(() => searchChats(conversations, query), [conversations, query])
  const sidebar = isIOS && wide
  const searching = !!query.trim()
  const actions = { archive, back: () => setArchive(false), onSearch: setQuery }
  const header = <ListHeader {...actions} />
  const notices = <ListNotices showLinks={!archive && !searching} openArchive={() => setArchive(true)} />
  const web = Platform.OS === 'web'
  const searchField = (sidebar || web) && <View style={{ paddingHorizontal: space.lg, paddingVertical: space.sm }}>
    <Field ref={search} inset icon={Search} symbol="magnifyingglass" testID="sidebar-search"
      nativeID={web ? 'chat-search' : undefined} accessibilityRole="search"
      accessibilityLabel={ru.chatSearch} placeholder={ru.chatSearch} returnKeyType="search"
      autoCapitalize="none" autoCorrect={false} value={query} onChangeText={setQuery}
      onKeyPress={web ? event => {
        const key: Partial<Pick<KeyboardEvent, 'key' | 'isComposing' | 'keyCode'>> = event.nativeEvent
        if (key.key === 'Escape' && !key.isComposing && key.keyCode !== 229) setQuery('')
      } : undefined}
      trailing={!!query && <IconButton label={ru.clearSearch} icon={CircleX} symbol="xmark.circle.fill"
        onPress={() => { setQuery(''); if (web) search.current?.focus() }} />} />
  </View>

  const list = <FlatList key={archive ? 'archive' : 'chats'} data={rows}
    contentInsetAdjustmentBehavior={isIOS ? 'automatic' : 'never'}
    keyboardDismissMode="on-drag" keyboardShouldPersistTaps="handled"
    // The native large title uses a negative scroll offset. RN otherwise clamps it
    // to zero when the keyboard appears or disappears, covering the first results.
    scrollToOverflowEnabled={isIOS}
    automaticallyAdjustKeyboardInsets={isIOS && focused && keyboardInset === undefined}
    style={keyboardInset ? { marginBottom: keyboardInset } : undefined}
    contentContainerStyle={{ flexGrow: 1, paddingVertical: isIOS ? 0 : space.sm }}
    keyExtractor={item => item.kind === 'system' ? 'security:' + accountId : item.membership_id}
    renderItem={({ item }) => item.kind === 'system'
      ? latest && <SecurityRow latest={latest} unread={unreadCount} selected={securitySelected} select={select} />
      : <ConversationRow item={item} accountId={accountId} selected={chat?.membership_id === item.membership_id}
          select={select} />}
    ListHeaderComponent={<>
      {sidebar && searchField}
      {notices}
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

  if (sidebar) return <Sidebar archive={archive} back={actions.back}>{list}</Sidebar>
  // The native stack finds its scroll view through the screen's first child.
  if (isIOS) return <>{list}{header}</>
  return <View style={{ flex: 1, backgroundColor: colors.surface }}>
    {header}{searchField}{list}
  </View>
}
