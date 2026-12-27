import { useIsFocused } from 'expo-router'
import { Archive, CircleX, MessageCircle, Search } from 'lucide-react-native'
import { createContext, useContext, useMemo, useRef, useState, type ComponentRef, type PropsWithChildren } from 'react'
import { FlatList, Platform, Pressable, View, useWindowDimensions, type TextInput } from 'react-native'
import { isIOS } from '../platform/apple'
import { Action, AppText, Center, Field, IconButton, Loading } from '../ui/controls'
import { space } from '../ui/metrics'
import { ru } from '../ui/strings'
import { useKeyboardInset } from '../ui/tablet'
import { useTheme } from '../ui/theme'
import { useChatPane, useSelectChat } from './chatContext'
import { visibleConversations } from './conversationList'
import { ConversationRow, SavedConversationRow, SecurityRow } from './conversations/ConversationRow'
import { ListHeader, ListNotices, Sidebar } from './conversations/Header'
import { explainOffline } from './offline/Connection'
import { groups } from './groups/strings'
import { useSecurityPreview } from './security/queries'

function useListFilters() {
  const [archive, setArchive] = useState(false)
  const [query, setQuery] = useState('')
  return { archive, setArchive, query, setQuery }
}

// Keep the two tabs' filters distinct across revalidation and iPad resizing.
// The provider is scoped to the current session above both screen trees.
type Filters = ReturnType<typeof useListFilters>
const ListFilters = createContext<Filters | null>(null)
const SearchFilters = createContext<Filters | null>(null)

export function ListFiltersProvider({ children }: PropsWithChildren) {
  const list = useListFilters()
  const search = useListFilters()
  return <ListFilters.Provider value={list}>
    <SearchFilters.Provider value={search}>{children}</SearchFilters.Provider>
  </ListFilters.Provider>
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
  const pane = useChatPane()
  const { chats, chat, wide, listWidth } = pane
  const live = 'local' in pane ? undefined : pane
  const { loadingChats, securitySelected = false } = live ?? {}
  const chatsError = live?.reconnecting ? undefined : live?.chatsError
  const reloadChats = 'local' in pane ? pane.local.retry : pane.reloadChats
  const keyboardInset = useKeyboardInset()
  const local = useListFilters()
  const { archive, setArchive, query, setQuery } = useContext(searchTab ? SearchFilters : ListFilters) ?? local
  const search = useRef<ComponentRef<typeof TextInput>>(null)
  const { latest, unreadCount } = useSecurityPreview()
  const select = useSelectChat()
  const accountId = 'local' in pane ? pane.local.owner.accountId : pane.session.profile.account_id
  const rows = useMemo(() => visibleConversations(chats, latest?.created_at, query, archive, searchTab),
    [chats, latest?.created_at, archive, query, searchTab])
  const archiveStart = searchTab ? rows.findIndex(row => row.kind !== 'system' && row.archived) : -1
  const sidebar = isIOS && wide
  const searching = !!query.trim()
  const findPerson = () => {
    const name = query.trim()
    if ('local' in pane) explainOffline(pane.local)
    else pane.show(name ? { lookup: name } : 'write')
  }
  const actions = { archive, back: () => setArchive(false), onSearch: setQuery }
  const header = <ListHeader {...actions} searchTab={searchTab} query={query} />
  const notices = <ListNotices showLinks={!searchTab && !archive && !searching} openArchive={() => setArchive(true)} />
  const web = Platform.OS === 'web'
  const searchField = (sidebar || web) && <View style={{ paddingHorizontal: space.lg, paddingVertical: space.sm }}>
    <Field ref={search} inset search icon={Search} symbol="magnifyingglass" testID="sidebar-search"
      nativeID={web ? 'chat-search' : undefined}
      accessibilityLabel={ru.chatSearch} label={web ? ru.chatSearch : undefined}
      placeholder={web ? ru.searchPlaceholder : ru.chatSearch} returnKeyType="search"
      autoCapitalize="none" autoCorrect={false} value={query} onChangeText={setQuery}
      onKeyPress={web ? event => {
        const key: Partial<Pick<KeyboardEvent, 'key' | 'isComposing' | 'keyCode'>> = event.nativeEvent
        if (key.key === 'Escape' && !key.isComposing && key.keyCode !== 229) setQuery('')
      } : undefined}
      trailing={!!query && <IconButton label={ru.clearSearch} icon={CircleX} symbol="xmark.circle.fill"
        onPress={() => { setQuery(''); if (web) search.current?.focus() }} />} />
  </View>

  const list = <FlatList testID={'local' in pane ? 'offline-list' : undefined} key={archive ? 'archive' : 'chats'} data={rows}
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
        {'local' in pane
          ? <SavedConversationRow item={item} accountId={accountId} wide={wide} listWidth={listWidth}
            selected={chat?.membership_id === item.membership_id} select={select} />
          : <ConversationRow item={item} accountId={accountId} selected={chat?.membership_id === item.membership_id}
            select={select} />}
      </>}
    ListHeaderComponent={<>
      {sidebar && searchField}
      {notices}
      {!!chatsError && rows.length > 0 && <Pressable onPress={reloadChats} accessibilityRole="button">
        <AppText style={{ padding: space.lg }} tone="danger">{chatsError} · {ru.tryAgain}</AppText>
      </Pressable>}
    </>}
    ListEmptyComponent={loadingChats ? <Loading text={ru.loadingChats} />
      : chatsError ? <Center text={chatsError} action={{ label: ru.tryAgain, onPress: reloadChats }} />
      : searching ? <EmptySearch searchTab={searchTab} findPerson={findPerson} />
      : archive ? <Center icon={Archive} symbol="archivebox" text={groups.archiveEmpty} />
      : <Center icon={MessageCircle} symbol="bubble.left.and.bubble.right" text={ru.noChats} subtitle={ru.start}
          action={{ label: ru.findPerson, icon: Search, symbol: 'magnifyingglass', onPress: findPerson }} />} />

  if (sidebar) return <Sidebar archive={archive} back={actions.back}>{list}</Sidebar>
  // The native stack finds its scroll view through the screen's first child.
  if (isIOS) return <>{list}{header}</>
  return <View style={{ flex: 1, backgroundColor: colors.canvas }}>
    {header}{searchField}{list}
  </View>
}
