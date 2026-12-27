import { Stack } from 'expo-router'
import { Archive, ChevronLeft, ChevronRight, Mail, SquarePen, X } from 'lucide-react-native'
import { useEffect, useLayoutEffect, useRef, type ReactNode } from 'react'
import { Platform, Pressable, StyleSheet, View, type ViewInstance } from 'react-native'
import { ScreenStack, ScreenStackHeaderLeftView, ScreenStackItem, type SearchBarCommands } from 'react-native-screens'
import { isIOS, isIPad, isIPhone } from '../../platform/apple'
import { AppText, IconButton } from '../../ui/controls'
import { layout, space } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { ru } from '../../ui/strings'
import { useProminentTint, useTheme } from '../../ui/theme'
import { usePageTitle } from '../../ui/usePageTitle'
import { useChatPane } from '../chatContext'
import { Connection, explainOffline } from '../offline/Connection'
import { SettingsButton as LocalSettingsButton } from '../settings/PreferenceList'
import { groups } from '../groups/strings'
import { ProfileButton } from './Profile'

type ListActions = {
  archive: boolean; back: () => void; onSearch: (text: string) => void
}

function SettingsButton() {
  const pane = useChatPane()
  return 'local' in pane ? <LocalSettingsButton onPress={() => pane.show('settings')} /> : <ProfileButton />
}

function ConnectionTitle() {
  return <Connection />
}

function newChat(pane: ReturnType<typeof useChatPane>) {
  if ('local' in pane) explainOffline(pane.local)
  else pane.show('write')
}

// The iPad list has its own navigation bar. Mounting Stack.Toolbar here would
// write to the selected conversation's navigation item in Expo Router.
export function Sidebar({ archive, back, children }: Omit<ListActions, 'onSearch'> & { children: ReactNode }) {
  const { colors, scheme } = useTheme()
  const prominentTint = useProminentTint()
  const pane = useChatPane()
  return <ScreenStack style={{ flex: 1 }}>
    <ScreenStackItem screenId="sidebar" style={StyleSheet.absoluteFill} activityState={2}
      contentStyle={{ flex: 1, backgroundColor: colors.canvas }}
      headerConfig={{
        title: archive ? groups.archive : ru.chats, color: colors.text, titleColor: colors.text,
        largeTitle: false, hideShadow: true,
        experimental_userInterfaceStyle: scheme, translucent: true, backgroundColor: 'transparent',
        headerLeftBarButtonItems: archive ? [{
          type: 'button', icon: { type: 'sfSymbol', name: 'chevron.backward' },
          accessibilityLabel: ru.back, onPress: back,
        }] : undefined,
        headerRightBarButtonItems: [{
          type: 'button', icon: { type: 'sfSymbol', name: 'square.and.pencil' }, variant: 'prominent',
          tintColor: prominentTint, accessibilityLabel: ru.write, onPress: () => newChat(pane),
        }],
        children: (!archive || 'local' in pane || pane.reconnecting) && <ScreenStackHeaderLeftView hidesSharedBackground>
          <View style={{ flexDirection: 'row', alignItems: 'center' }}>
            {!archive && <SettingsButton />}
            <Connection compact />
          </View>
        </ScreenStackHeaderLeftView>,
      }}>
      {children}
    </ScreenStackItem>
  </ScreenStack>
}

export function ListHeader({ archive, back, onSearch, searchTab, query }: ListActions & { searchTab: boolean; query: string }) {
  const { colors } = useTheme()
  const prominentTint = useProminentTint()
  const pane = useChatPane()
  const { chat } = pane
  const securitySelected = 'local' in pane ? false : pane.securitySelected
  const searchBar = useRef<SearchBarCommands>(null)
  const initialQuery = useRef(query)
  useEffect(() => {
    if ((!isIPad && !searchTab) || !initialQuery.current) return
    // Expo installs the native header after the screen mounts. Seed it once
    // so subsequent keystrokes and cursor placement stay under UIKit's control.
    const frame = requestAnimationFrame(() => searchBar.current?.setText(initialQuery.current))
    return () => cancelAnimationFrame(frame)
  }, [])
  const title = archive ? groups.archive : ru.chats
  usePageTitle(securitySelected ? ru.factors : chat ? ru.thread : title)
  const previous = useRef(archive)
  const backButton = useRef<ViewInstance>(null)
  useLayoutEffect(() => {
    if (Platform.OS !== 'web' || previous.current === archive) return
    previous.current = archive
    if (archive) backButton.current?.focus()
    else (document.getElementById('archive-link') ?? document.getElementById('chat-search'))?.focus()
  }, [archive])
  const write = () => newChat(pane)
  const phoneList = isIPhone && !archive
  const connecting = 'local' in pane || pane.reconnecting
  const search = isIOS && (isIPad || searchTab) && <Stack.SearchBar ref={searchBar} placement={searchTab ? 'automatic' : 'stacked'}
    placeholder={searchTab ? ru.searchPlaceholder : ru.chatSearch} autoCapitalize="none"
    tintColor={colors.accent} textColor={colors.text} cancelButtonText={groups.cancel}
    hideWhenScrolling={!searchTab && !query} obscureBackground={false} onChangeText={event => onSearch(event.nativeEvent.text)}
    onCancelButtonPress={() => onSearch('')} />
  if (searchTab) return search
  if (isIOS) return <>
    {/* Center the retry control in the navigation bar independently of the
        different widths of the leading title and trailing compose button. */}
    <Stack.Screen options={{
      title: phoneList ? '' : title,
      headerTitle: phoneList && connecting ? ConnectionTitle : undefined,
    }} />
    <Stack.Toolbar placement="left">
      {archive
        ? <Stack.Toolbar.Button icon="chevron.backward" accessibilityLabel={ru.back} onPress={back} />
        : <Stack.Toolbar.View hidesSharedBackground>
          <View style={styles.leading}>
            {isIPad ? <SettingsButton /> :
              <AppText accessibilityRole="header" testID="chats-title" variant="title" numberOfLines={1}
                maxFontSizeMultiplier={1.15} style={styles.phoneTitle}>{title}</AppText>}
            {isIPad && <Connection compact />}
          </View>
        </Stack.Toolbar.View>}
    </Stack.Toolbar>
    <Stack.Toolbar placement="right">
      {archive && connecting &&
        <Stack.Toolbar.View hidesSharedBackground><Connection compact /></Stack.Toolbar.View>}
      <Stack.Toolbar.Button icon="square.and.pencil" accessibilityLabel={ru.write}
        variant="prominent" tintColor={prominentTint} onPress={write} />
    </Stack.Toolbar>
    {search}
  </>
  return <View style={styles.header}>
    {archive ? <IconButton ref={backButton} icon={ChevronLeft} onPress={back} label={ru.back} /> : <ProfileButton />}
    <AppText accessibilityRole={chat || securitySelected ? undefined : 'header'} headingLevel={1}
      variant="title" style={styles.title}>{title}</AppText>
    <Pressable onPress={write} accessibilityRole="button" accessibilityLabel={ru.write}
      {...{ dataSet: { sc: 'primary' } }}
      style={({ pressed }) => [layout.icon, { backgroundColor: pressed ? colors.text : colors.accent }]}>
      <SymbolIcon icon={SquarePen} color={colors.onAccent} size={21} />
    </Pressable>
  </View>
}

export function ListNotices({ showLinks, openArchive }: { showLinks: boolean; openArchive: () => void }) {
  const pane = useChatPane()
  const { chats } = pane
  const live = 'local' in pane ? undefined : pane
  const invitations = live?.incoming.data?.items.length ?? 0
  const archived = showLinks ? chats.filter(row => row.archived && !row.hidden) : []
  return <>
    {live?.accessLost && <View style={[layout.row, { paddingLeft: space.lg }]}>
      <AppText tone="danger" accessibilityRole="alert" style={{ flex: 1 }}>{groups.accessLost}</AppText>
      <IconButton label={ru.close} icon={X} symbol="xmark" onPress={live.dismissNotice} />
    </View>}
    {showLinks && live && (invitations > 0 || live.incoming.isError) &&
      <ListLink inbox count={invitations} onPress={() => live.show('incoming')} />}
    {archived.length > 0 && <ListLink count={archived.reduce((sum, item) => sum + item.unread_count, 0)}
      onPress={openArchive} />}
  </>
}

function ListLink({ inbox, count, onPress }: { inbox?: boolean; count: number; onPress: () => void }) {
  const { colors } = useTheme()
  const { wide } = useChatPane()
  const label = inbox ? groups.incoming : groups.archive
  return <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel={label}
    nativeID={Platform.OS === 'web' && !inbox ? 'archive-link' : undefined}
    accessibilityValue={count ? { text: inbox ? String(count) : ru.unread(count) } : undefined}
    style={({ pressed }) => [layout.row, styles.link, wide && { gap: space.sm, cursor: 'pointer' }, { borderColor: colors.divider,
      backgroundColor: pressed ? colors.pressed : colors.canvas }]}>
    <View style={{ width: isIOS && !wide ? 52 : 44, alignItems: 'center' }}>
      <SymbolIcon icon={inbox ? Mail : Archive} symbol={inbox ? 'envelope' : 'archivebox'}
        color={colors.text} size={21} />
    </View>
    <AppText variant={wide ? 'callout' : 'body'} style={{ flex: 1, fontWeight: '500' }}>{label}</AppText>
    {count > 0 && <AppText variant="callout" tone="accent" style={{ fontWeight: '600' }}>{count}</AppText>}
    <SymbolIcon icon={ChevronRight} symbol="chevron.forward" size={16} color={colors.secondary} />
  </Pressable>
}

const styles = StyleSheet.create({
  leading: { flexDirection: 'row', alignItems: 'center', gap: space.md },
  phoneTitle: { fontSize: 32, fontWeight: '700', lineHeight: 38, letterSpacing: -.6 },
  header: { flexDirection: 'row', alignItems: 'center', paddingHorizontal: space.lg, gap: space.md,
    paddingTop: space.md, paddingBottom: space.xs },
  title: { flex: 1, fontSize: 26, lineHeight: 32, fontWeight: '700', letterSpacing: -.55 },
  link: { paddingHorizontal: space.lg, paddingVertical: space.sm,
    borderBottomWidth: StyleSheet.hairlineWidth },
})
