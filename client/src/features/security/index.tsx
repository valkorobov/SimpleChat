import { ArrowDown, ArrowLeft, LockKeyhole, PanelLeft, ShieldCheck } from 'lucide-react-native'
import { useCallback, useEffect, useRef, useState } from 'react'
import { FlatList, Platform, Text, View, type NativeScrollEvent, type NativeSyntheticEvent } from 'react-native'
import type { SecurityEvent } from '../../api/security'
import { isIPad } from '../../platform/apple'
import { Center, IconButton } from '../../ui/controls'
import { ru } from '../../ui/strings'
import { useKeyboardInset } from '../../ui/tablet'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { EventButton, MoreEvents, Status } from './Entries'
import { firstUnread } from './events'
import { useEvents, useSecurityReads } from './queries'
import { Shield } from './Shield'
import { security } from './strings'

export { SecurityDetail, SecurityJournal } from './Entries'

export function SecurityThread({ back }: { back: () => void }) {
  const { colors } = useTheme()
  const { wide, toggleSidebar, sidebarHidden } = useChats()
  const keyboardInset = useKeyboardInset()
  const feed = useEvents(true)
  return <View style={{ flex: 1, backgroundColor: colors.canvas, paddingBottom: keyboardInset }}>
    <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12, paddingVertical: 12, paddingHorizontal: 16,
      borderBottomWidth: 1, borderColor: colors.divider, backgroundColor: colors.surface }}>
      {!wide && <IconButton icon={ArrowLeft} symbol="chevron.backward" label={ru.back} onPress={back} />}
      {isIPad && wide && <IconButton icon={PanelLeft} symbol="sidebar.left" onPress={toggleSidebar}
        label={sidebarHidden ? ru.showSidebar : ru.hideSidebar} />}
      <Shield size={44} />
      <View style={{ gap: 4, flex: 1, minWidth: 0 }} nativeID={Platform.OS === 'web' ? 'thread-title' : undefined}
        tabIndex={Platform.OS === 'web' ? -1 : undefined}>
        <Text accessibilityRole="header" numberOfLines={1}
          style={{ fontSize: 18, fontWeight: '600', color: colors.text }}>{security.title}</Text>
        <Text style={{ fontSize: 14, color: colors.secondary }}>{security.subtitle}</Text>
      </View>
    </View>
    <Status loading={feed.isPending} error={feed.error} retry={feed.refetch} />
    {feed.rows.length > 0 ? <SecurityHistory feed={feed} /> :
      feed.isSuccess ? <Center icon={ShieldCheck} text={security.noAlerts} /> : <View style={{ flex: 1 }} />}
    <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 8, padding: 16,
      borderTopWidth: 1, borderColor: colors.divider, backgroundColor: colors.surface }}>
      <LockKeyhole color={colors.secondary} size={16} />
      <Text style={{ color: colors.secondary, fontSize: 15 }}>{security.readOnly}</Text>
    </View>
  </View>
}

function SecurityHistory({ feed }: { feed: ReturnType<typeof useEvents> }) {
  const { colors } = useTheme()
  const { show } = useChats()
  const [opening] = useState(() => ({ unread: feed.unread, latest: feed.rows.at(-1)!.id }))
  const unreadIndex = firstUnread(feed.rows, opening)
  const { viewport, jump, track, ready, schedule } = useSecurityReads(feed)
  const list = useRef<FlatList<SecurityEvent>>(null)
  const scroll = useRef({ y: 0, height: 0, firstId: feed.rows[0]?.id, pinned: true })
  const [away, setAway] = useState(false)
  const latest = useCallback(() => {
    scroll.current.pinned = true
    if (Platform.OS === 'ios') list.current?.getNativeScrollRef()?.scrollToEnd({ animated: false })
    else list.current?.scrollToOffset({ offset: scroll.current.height, animated: false })
  }, [])
  useEffect(() => {
    // During a native push iOS can omit the initial content-size callback.
    // Position the list once, then let the usual focus and text visibility checks decide what was read.
    if (Platform.OS !== 'ios' || scroll.current.height) return
    const frame = requestAnimationFrame(() => {
      if (scroll.current.height) return
      if (scroll.current.pinned) latest()
      ready()
    })
    return () => cancelAnimationFrame(frame)
  }, [latest, ready])
  function onScroll({ nativeEvent }: NativeSyntheticEvent<NativeScrollEvent>) {
    const { contentOffset, contentSize, layoutMeasurement } = nativeEvent
    const state = scroll.current
    state.y = Math.max(0, contentOffset.y)
    state.pinned = contentSize.height - state.y - layoutMeasurement.height < 48
    setAway(!state.pinned)
    schedule()
  }
  function resize(_: number, height: number) {
    const state = scroll.current
    const firstId = feed.rows[0]?.id
    if (state.pinned) {
      list.current?.scrollToOffset({ offset: height, animated: false })
    } else if (Platform.OS === 'web' && firstId < state.firstId) {
      list.current?.scrollToOffset({ offset: state.y + height - state.height, animated: false })
    }
    state.height = height
    state.firstId = firstId
    ready()
  }
  return (
    <View style={{ flex: 1 }} ref={viewport} collapsable={false}>
      <FlatList data={feed.rows} ref={list} keyExtractor={event => String(event.id)}
        initialNumToRender={50} maxToRenderPerBatch={50} contentContainerStyle={{ padding: 16 }}
        ListHeaderComponent={<MoreEvents feed={feed} />}
        onContentSizeChange={resize} onScroll={onScroll} scrollEventThrottle={16}
        onLayout={() => { if (scroll.current.pinned) latest(); schedule() }}
        maintainVisibleContentPosition={Platform.OS === 'web' ? undefined : { minIndexForVisible: 1 }}
        renderItem={({ item, index }) => <View style={{ maxWidth: 520, width: '100%', alignSelf: 'center', marginBottom: 8 }}>
          {index === unreadIndex && <Text style={{ color: colors.accent, fontSize: 14, fontWeight: '600',
            textAlign: 'center', marginBottom: 8 }}>{security.newEvents}</Text>}
          <EventButton event={item} onPress={() => show({ eventId: item.id })} track={track} />
        </View>} />
      {away && <View ref={jump} collapsable={false} style={{ position: 'absolute', right: 16, bottom: 16,
        backgroundColor: colors.surface, borderRadius: 22, borderWidth: 1, borderColor: colors.divider }}>
        <IconButton icon={ArrowDown} label={security.bottom} onPress={latest} />
      </View>}
    </View>
  )
}
