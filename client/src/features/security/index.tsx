import { useRouter } from 'expo-router'
import { ArrowDown, ArrowLeft, LockKeyhole, ShieldCheck } from 'lucide-react-native'
import { useRef, useState } from 'react'
import { FlatList, Platform, Pressable, Text, View, type NativeScrollEvent, type NativeSyntheticEvent } from 'react-native'
import type { SecurityEvent } from '../../api/security'
import { Center, IconButton } from '../../ui/controls'
import { localTime, ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { EventButton, MoreEvents, Status } from './Entries'
import { firstUnread } from './events'
import { useEvents, useSecurityPreview, useSecurityReads } from './queries'
import { security, titleFor } from './strings'

export { SecurityDetail, SecurityJournal } from './Entries'
export { useSecurityPreview } from './queries'

function Shield({ size }: { size: number }) {
  const { colors } = useTheme()
  return <View aria-hidden style={{ width: size, height: size, borderRadius: size / 2,
    alignItems: 'center', justifyContent: 'center', backgroundColor: colors.accent }}>
    <ShieldCheck color={colors.onAccent} size={26} />
  </View>
}

export function SecurityRow({ onPress }: { onPress: () => void }) {
  const { colors } = useTheme()
  const { securitySelected } = useChats()
  const { latest, unreadCount } = useSecurityPreview()
  if (!latest) return null
  const label = unreadCount ? security.title + ', ' + ru.unread(unreadCount).toLowerCase() : security.title
  return <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel={label}
    accessibilityState={{ selected: securitySelected }}
    style={({ pressed }) => ({
      flexDirection: 'row', alignItems: 'center', gap: 12, marginHorizontal: 8, padding: 12,
      borderRadius: 16, backgroundColor: securitySelected ? colors.sent : pressed ? colors.reaction : colors.surface,
    })}>
    <Shield size={48} />
    <View style={{ flex: 1, gap: 4 }}>
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8 }}>
        <Text numberOfLines={1} style={{ color: colors.text, fontSize: 16, fontWeight: '600', flex: 1 }}>
          {security.title}
        </Text>
        <Text style={{ color: colors.secondary, fontSize: 13 }}>{localTime(latest.created_at)}</Text>
      </View>
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8 }}>
        <Text numberOfLines={1} style={{ color: colors.secondary, fontSize: 15, lineHeight: 22, flex: 1 }}>
          {titleFor(latest)}
        </Text>
        {unreadCount > 0 && <View style={{ minWidth: 22, paddingHorizontal: 6,
          borderRadius: 12, alignItems: 'center', backgroundColor: colors.accent }}>
          <Text accessibilityLabel={ru.unread(unreadCount)}
            style={{ color: colors.onAccent, lineHeight: 22, fontSize: 13, fontWeight: '600' }}>
            {unreadCount}
          </Text>
        </View>}
      </View>
    </View>
  </Pressable>
}

export function SecurityThread() {
  const { colors } = useTheme()
  const { wide } = useChats()
  const router = useRouter()
  const back = () => router.canGoBack() ? router.back() : router.replace('/chats')
  const feed = useEvents(true)
  return <View style={{ flex: 1, backgroundColor: colors.canvas }}>
    <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12, paddingVertical: 12, paddingHorizontal: 16,
      borderBottomWidth: 1, borderColor: colors.divider, backgroundColor: colors.surface }}>
      {!wide && <IconButton icon={ArrowLeft} label={ru.back} onPress={back} />}
      <Shield size={44} />
      <View style={{ gap: 4, flex: 1 }}>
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
  const read = useSecurityReads(feed)
  const list = useRef<FlatList<SecurityEvent>>(null)
  const scroll = useRef({ y: 0, height: 0, firstId: feed.rows[0]?.id, pinned: true })
  const [away, setAway] = useState(false)
  function latest() {
    scroll.current.pinned = true
    list.current?.scrollToOffset({ offset: scroll.current.height, animated: false })
  }
  function onScroll({ nativeEvent }: NativeSyntheticEvent<NativeScrollEvent>) {
    const { contentOffset, contentSize, layoutMeasurement } = nativeEvent
    const state = scroll.current
    state.y = Math.max(0, contentOffset.y)
    state.pinned = contentSize.height - state.y - layoutMeasurement.height < 48
    setAway(!state.pinned)
    read.schedule()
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
    read.ready()
  }
  return (
    <View style={{ flex: 1 }} ref={read.viewport} collapsable={false}>
      <FlatList data={feed.rows} ref={list} keyExtractor={event => String(event.id)}
        initialNumToRender={50} maxToRenderPerBatch={50} contentContainerStyle={{ padding: 16 }}
        ListHeaderComponent={<MoreEvents feed={feed} />}
        onContentSizeChange={resize} onScroll={onScroll} scrollEventThrottle={16}
        onLayout={() => { if (scroll.current.pinned) latest(); read.schedule() }}
        maintainVisibleContentPosition={Platform.OS === 'web' ? undefined : { minIndexForVisible: 1 }}
        renderItem={({ item, index }) => <View style={{ maxWidth: 520, width: '100%', alignSelf: 'center', marginBottom: 8 }}>
          {index === unreadIndex && <Text style={{ color: colors.accent, fontSize: 14, fontWeight: '600',
            textAlign: 'center', marginBottom: 8 }}>{security.newEvents}</Text>}
          <EventButton event={item} onPress={() => show({ eventId: item.id })} track={read.track} />
        </View>} />
      {away && <View style={{ position: 'absolute', right: 16, bottom: 16,
        backgroundColor: colors.surface, borderRadius: 22, borderWidth: 1, borderColor: colors.divider }}>
        <IconButton icon={ArrowDown} label={security.bottom} onPress={latest} />
      </View>}
    </View>
  )
}
