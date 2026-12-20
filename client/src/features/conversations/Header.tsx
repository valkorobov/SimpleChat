import { Stack } from 'expo-router'
import { Archive, ChevronLeft, ChevronRight, Mail, MessageSquarePlus, Settings, X } from 'lucide-react-native'
import { Pressable, StyleSheet, View } from 'react-native'
import { isIPhone } from '../../platform/iphone'
import { AppText, IconButton } from '../../ui/controls'
import { layout, space } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { groups } from '../groups/strings'
import { ProfileButton } from './Profile'

export function ListHeader({ archive, back, onSearch }: {
  archive: boolean; back: () => void; onSearch: (text: string) => void
}) {
  const { colors } = useTheme()
  const { show } = useChats()
  const title = archive ? groups.archive : ru.chats
  const write = () => show('write')
  if (isIPhone) return <>
    <Stack.Screen options={{ title }} />
    <Stack.Toolbar placement="left">
      {archive
        ? <Stack.Toolbar.Button icon="chevron.backward" accessibilityLabel={ru.back} onPress={back} />
        : <Stack.Toolbar.View hidesSharedBackground><ProfileButton /></Stack.Toolbar.View>}
    </Stack.Toolbar>
    <Stack.Toolbar placement="right">
      <Stack.Toolbar.Button icon="square.and.pencil" accessibilityLabel={ru.write}
        variant="prominent" tintColor={colors.accent} onPress={write} />
    </Stack.Toolbar>
    <Stack.SearchBar placement="stacked" placeholder={ru.chatSearch} autoCapitalize="none"
      tintColor={colors.accent} textColor={colors.text} cancelButtonText={groups.cancel}
      hideWhenScrolling obscureBackground={false} onChangeText={event => onSearch(event.nativeEvent.text)}
      onCancelButtonPress={() => onSearch('')} />
  </>
  return <View style={[styles.header, { borderBottomColor: colors.divider }]}>
    {archive && <IconButton icon={ChevronLeft} onPress={back} label={ru.back} />}
    <AppText accessibilityRole="header" variant="title" style={styles.title}>{title}</AppText>
    <IconButton icon={Settings} onPress={() => show('settings')} label={ru.settings} />
    <IconButton icon={MessageSquarePlus} onPress={write} label={ru.write} />
  </View>
}

export function ListNotices({ showLinks, openArchive }: { showLinks: boolean; openArchive: () => void }) {
  const { chats, accessLost, dismissNotice, incoming, show } = useChats()
  const invitations = incoming.data?.items.length ?? 0
  const archived = showLinks ? chats.filter(row => row.archived && !row.hidden) : []
  return <>
    {accessLost && <View style={[layout.row, { paddingLeft: space.lg }]}>
      <AppText tone="danger" accessibilityRole="alert" style={{ flex: 1 }}>{groups.accessLost}</AppText>
      <IconButton label={ru.close} icon={X} symbol="xmark" onPress={dismissNotice} />
    </View>}
    {showLinks && (invitations > 0 || incoming.isError) &&
      <ListLink inbox count={invitations} onPress={() => show('incoming')} />}
    {archived.length > 0 && <ListLink count={archived.reduce((sum, item) => sum + item.unread_count, 0)}
      onPress={openArchive} />}
  </>
}

function ListLink({ inbox, count, onPress }: { inbox?: boolean; count: number; onPress: () => void }) {
  const { colors } = useTheme()
  const label = inbox ? groups.incoming : groups.archive
  return <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel={label}
    accessibilityValue={count ? { text: inbox ? String(count) : ru.unread(count) } : undefined}
    style={({ pressed }) => [layout.row, styles.link, { borderColor: colors.divider,
      backgroundColor: pressed ? colors.pressed : colors.surface }]}>
    <View style={{ width: isIPhone ? 52 : 20, alignItems: 'center' }}>
      <SymbolIcon icon={inbox ? Mail : Archive} symbol={inbox ? 'envelope' : 'archivebox'}
        color={colors.accent} size={21} />
    </View>
    <AppText style={{ flex: 1, fontWeight: '500' }}>{label}</AppText>
    {count > 0 && <AppText variant="callout" tone="accent" style={{ fontWeight: '600' }}>{count}</AppText>}
    <SymbolIcon icon={ChevronRight} symbol="chevron.forward" size={16} color={colors.secondary} />
  </Pressable>
}

const styles = StyleSheet.create({
  header: { flexDirection: 'row', alignItems: 'center', paddingHorizontal: space.lg,
    paddingVertical: space.md, borderBottomWidth: 1 },
  title: { flex: 1, fontSize: 24, lineHeight: 30, fontWeight: '700' },
  link: { paddingHorizontal: isIPhone ? space.lg : space.xl, paddingVertical: space.sm,
    borderBottomWidth: StyleSheet.hairlineWidth },
})
