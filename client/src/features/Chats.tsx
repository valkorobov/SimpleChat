import { useIsFocused } from 'expo-router'
import { Archive, CircleX, MessageCircle, Search } from 'lucide-react-native'
import { createContext, useContext, useMemo, useRef, useState, type ComponentRef, type PropsWithChildren } from 'react'
import { ActivityIndicator, FlatList, Platform, Pressable, View, useWindowDimensions, type TextInput } from 'react-native'
import { isIOS } from '../platform/apple'
import { Action, AppText, Center, Field, IconButton } from '../ui/controls'
import { space } from '../ui/metrics'
import { ru } from '../ui/strings'
import { useKeyboardInset } from '../ui/tablet'
import { useTheme } from '../ui/theme'
import { useChats, useSelectChat } from './chatContext'
import { searchChats, searchTabResults, withSecurity } from './conversationList'
import { ConversationRow, SecurityRow } from './conversations/ConversationRow'
import { ListHeader, ListNotices, Sidebar } from './conversations/Header'
import { groups } from './groups/strings'
import { useSecurityPreview } from './security/queries'

function useListFilters() {
  const [archive, setArchive] = useState(false)
  const [query, setQuery] = useState('')
  return { archive, setArchive, query, setQuery }
}

// Only iPad swaps list instances on resize. Keep these filters above both
// routes, separate from the thread so typing doesn't update the whole chat.
const TabletFilters = createContext<ReturnType<typeof useListFilters> | null>(null)

export function TabletListProvider({ children }: PropsWithChildren) {
  const filters = useListFilters()
  return <TabletFilters.Provider value={filters}>{children}</TabletFilters.Provider>
}

function EmptySearch({ searchTab, findPerson }: { searchTab: boolean; findPerson: () => void }) {
  const { width, height, fontScale } = useWindowDimensions()
  const action = { label: ru.findPerson, onPress: findPerson }
  // The iPhone search field sits immediately above the keyboard. In landscape
  // only one row fits. Allow the same row to wrap and scroll at large text sizes.
  if (searchTab && (width > height || fontScale > 1.15)) {
    return <View style={{ flexDirection: 'row', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'center',
      padding: space.sm, columnGap: space.lg, rowGap: space.sm }}>
      <AppText role="status" variant="headline" style={{ textAlign: 'center' }}>{ru.noMatches}</AppText>
      <View style={{ maxWidth: '100%' }}><Action {...action} /></View>
    </View>
  }
  return <Center icon={Search} symbol="magnifyingglass" text={ru.noMatches} subtitle={ru.searchHint} action={action} />
}

export function Chats({ searchTab = false }: { searchTab?: boolean }) {
  const { colors } = useTheme()
  const focused = useIsFocused()
  const { chats, chat, session, loadingChats, chatsError, reloadChats, show, securitySelected, wide } = useChats()
  const keyboardInset = useKeyboardInset()
  const local = useListFilters()
  const { archive, setArchive, query, setQuery } = useContext(TabletFilters) ?? local
  const search = useRef<ComponentRef<typeof TextInput>>(null)
  const { latest, unreadCount } = useSecurityPreview()
  const select = useSelectChat()
  const accountId = session.profile.account_id
  const rows = useMemo(() => searchTab
    ? searchTabResults(chats, latest?.created_at, query)
    : searchChats(withSecurity(chats, latest?.created_at, archive), query),
    [chats, latest?.created_at, archive, query, searchTab])
  const archiveStart = searchTab ? rows.findIndex(row => row.kind !== 'system' && row.archived) : -1
  const sidebar = isIOS && wide
  const searching = !!query.trim()
  const findPerson = () => {
    const name = query.trim()
    show(name ? { lookup: name } : 'write')
  }
  const actions = { archive, back: () => setArchive(false), onSearch: setQuery }
  const header = <ListHeader {...actions} searchTab={searchTab} query={query} />
  const notices = <ListNotices showLinks={!searchTab && !archive && !searching} openArchive={() => setArchive(true)} />
  const web = Platform.OS === 'web'
  const searchField = (sidebar || web) && <View style={{ paddingHorizontal: space.lg, paddingVertical: space.sm }}>
    <Field ref={search} inset search icon={Search} symbol="magnifyingglass" testID="sidebar-search"
      nativeID={web ? 'chat-search' : undefined}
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
    // Keep empty search results above the native bottom search field and keyboard.
    contentContainerStyle={{ flexGrow: searchTab ? 0 : 1, paddingVertical: isIOS ? 0 : space.sm }}
    keyExtractor={item => item.kind === 'system' ? 'security:' + accountId : item.membership_id}
    renderItem={({ item, index }) => item.kind === 'system'
      ? latest && <SecurityRow latest={latest} unread={unreadCount} selected={securitySelected} select={select} />
      : <>
        {index === archiveStart && <AppText accessibilityRole="header" variant="headline"
          style={{ padding: space.lg, paddingBottom: space.xs }}>{groups.archive}</AppText>}
        <ConversationRow item={item} accountId={accountId} selected={chat?.membership_id === item.membership_id}
          select={select} />
      </>}
    ListHeaderComponent={<>
      {sidebar && searchField}
      {notices}
      {!!chatsError && rows.length > 0 && <Pressable onPress={reloadChats} accessibilityRole="button">
        <AppText style={{ padding: space.lg }} tone="danger">{chatsError} · {ru.tryAgain}</AppText>
      </Pressable>}
    </>}
    ListEmptyComponent={loadingChats ? <View style={{ alignItems: 'center', padding: space.xxl, gap: space.sm }}>
        <ActivityIndicator aria-hidden color={colors.accent} />
        <AppText role="status" accessibilityLiveRegion="polite" tone="secondary">{ru.loadingChats}</AppText>
      </View>
      : chatsError ? <Center text={chatsError} action={{ label: ru.tryAgain, onPress: reloadChats }} />
      : searching ? <EmptySearch searchTab={searchTab} findPerson={findPerson} />
      : archive ? <Center icon={Archive} symbol="archivebox" text={groups.archiveEmpty} />
      : <Center icon={MessageCircle} symbol="bubble.left.and.bubble.right" text={ru.noChats} subtitle={ru.start}
          action={{ label: ru.findPerson, icon: Search, symbol: 'magnifyingglass', onPress: findPerson }} />} />

  if (sidebar) return <Sidebar archive={archive} back={actions.back}>{list}</Sidebar>
  // The native stack finds its scroll view through the screen's first child.
  if (isIOS) return <>{list}{header}</>
  return <View style={{ flex: 1, backgroundColor: colors.surface }}>
    {header}{searchField}{list}
  </View>
}
