import { Link } from 'expo-router'
import { Pin, PinOff } from 'lucide-react-native'
import { useEffect, useRef, useState, type ReactNode } from 'react'
import { ActivityIndicator, Animated, Platform, Pressable, StyleSheet, View,
  type GestureResponderEvent, type ViewInstance } from 'react-native'
import type { Chat } from '../api/chat'
import { chatCommands } from '../api/groups'
import { isIOS, isIPad } from '../platform/apple'
import { ContextActions, nativeActions } from '../ui/interactions'
import { AppText } from '../ui/controls'
import { space } from '../ui/metrics'
import { SymbolIcon } from '../ui/platform'
import { useTheme } from '../ui/theme'
import { useChats } from './chatContext'
import { canPin, chatShortcuts, conversationPath, pinSwipe } from './conversationList'
import { useGroupTask } from './groups/controls'
import { groups } from './groups/strings'

type Start = { x: number; y: number; pinned: boolean }
const actionWidth = 108

export function ChatRowButton({ item, select, label, selected, children }: {
  item: Chat; select: (chat: Chat) => void; label: string; selected: boolean; children: ReactNode
}) {
  const { colors, reduceMotion } = useTheme()
  const { session, show, dismissNotice, wide, onMenuVisible } = useChats()
  const link = isIOS && !isIPad
  const rounded = !isIOS || wide
  const { busy, run, feedback } = useGroupTask()
  const shortcuts = chatShortcuts(item)
  const pinned = !!item.pinned_at
  const pin = shortcuts.find(action => action.name === 'pin')
  const row = useRef<ViewInstance>(null)
  const start = useRef<Start | null>(null)
  const [offset] = useState(() => new Animated.Value(0))
  const swipe = Platform.OS === 'ios' && canPin(item)
  const menu = () => {
    start.current = null
    show({ rowMembershipId: item.membership_id })
  }
  function apply(action: typeof shortcuts[number]) {
    if (!busy) void run(() => chatCommands(session.session_id, item).preferences(action.fields))
  }

  useEffect(() => {
    if (Platform.OS !== 'web' || !row.current) return
    const node = row.current as unknown as HTMLElement
    function open(event: Event) {
      event.preventDefault()
      show({ rowMembershipId: item.membership_id })
    }
    function key(event: KeyboardEvent) {
      if (event.key === 'ContextMenu' || (event.shiftKey && event.key === 'F10')) open(event)
    }
    node.addEventListener('contextmenu', open)
    node.addEventListener('keydown', key)
    return () => {
      node.removeEventListener('contextmenu', open)
      node.removeEventListener('keydown', key)
    }
  }, [show, item.membership_id])

  // Capture only a deliberate horizontal movement. The nested Pressable keeps
  // taps and long presses, and FlatList remains free to handle vertical scrolling.
  function movement({ nativeEvent: { pageX, pageY, touches } }: GestureResponderEvent) {
    const origin = start.current
    if (!origin || touches.length > 1 || origin.pinned !== pinned || !swipe || busy) return 'cancel'
    return pinSwipe(pageX - origin.x, pageY - origin.y)
  }
  function move(event: GestureResponderEvent) {
    if (movement(event) === 'cancel') start.current = null
    const dx = start.current ? event.nativeEvent.pageX - start.current.x : 0
    offset.setValue(Math.max(-actionWidth, Math.min(dx, 0)))
  }
  function reset() {
    start.current = null
    if (reduceMotion) return offset.setValue(0)
    Animated.timing(offset, { toValue: 0, duration: 160, useNativeDriver: true }).start()
  }
  const handlers = swipe ? {
    onStartShouldSetResponderCapture({ nativeEvent: { pageX, pageY, touches } }: GestureResponderEvent) {
      start.current = touches.length === 1 && !busy ? { x: pageX, y: pageY, pinned } : null
      return false
    },
    onMoveShouldSetResponderCapture(event: GestureResponderEvent) {
      const direction = movement(event)
      if (direction === 'cancel') start.current = null
      return direction === 'drag' || direction === 'commit'
    },
    onResponderGrant: move,
    onResponderMove: move,
    onResponderRelease(event: GestureResponderEvent) {
      if (pin && movement(event) === 'commit') apply(pin)
      reset()
    },
    onResponderTerminate: reset,
  } : {}
  const button = <Pressable ref={row} testID={'chat-row-' + item.chat_id}
    onPress={link ? undefined : () => select(item)} onLongPress={link || nativeActions ? undefined : menu}
    role="button" accessibilityLabel={label} accessibilityState={{ selected }} aria-busy={busy}
    accessibilityActions={[...shortcuts.map(({ name, label }) => ({ name, label })),
      { name: 'menu', label: groups.chatInfo }]}
    onAccessibilityAction={({ nativeEvent: { actionName } }) => {
      if (actionName === 'menu') return menu()
      const action = shortcuts.find(action => action.name === actionName)
      if (action) apply(action)
    }}
    style={{ borderRadius: rounded ? 16 : 0, cursor: isIPad ? 'pointer' : undefined,
      backgroundColor: selected ? colors.selected : colors.surface }}>
    {({ pressed }) => <View style={[styles.button, rounded && { borderRadius: 16 },
      pressed && { backgroundColor: colors.pressed }]}>
      {isIPad && <ContextActions onVisible={visible => onMenuVisible('row:' + item.membership_id, visible)} items={[
        ...(busy ? [] : shortcuts).map(action => ({
          id: action.label, title: action.label, symbol: action.symbol, run: () => apply(action),
        })),
        { id: 'info', title: groups.chatInfo, symbol: 'info.circle', run: menu },
      ]} />}
      <View style={{ flex: 1 }}>{children}</View>
      {busy && <ActivityIndicator style={{ marginRight: space.md }} color={colors.accent} />}
    </View>}
  </Pressable>

  // No Link.Preview: a long press must not mount the thread, load history or move the read cursor.
  const trigger = link ? <Link href={conversationPath(item)} push asChild onPress={dismissNotice}>
    <Link.Trigger>{button}</Link.Trigger>
    <Link.Menu>
      {shortcuts.map(action => <Link.MenuAction key={action.label} icon={action.symbol}
        onPress={() => apply(action)} disabled={busy}>{action.label}</Link.MenuAction>)}
      <Link.MenuAction icon="info.circle" onPress={menu}>{groups.chatInfo}</Link.MenuAction>
    </Link.Menu>
  </Link> : button

  return <View style={rounded && styles.inset}>
    <View {...handlers} style={swipe && { overflow: 'hidden', borderRadius: rounded ? 16 : 0 }}>
      {swipe && pin ? <>
        {/* UIKit lifts the pressed row for its menu. Reveal this layer only during a swipe. */}
        <Animated.View pointerEvents="none" aria-hidden style={[styles.swipe, { backgroundColor: colors.accent,
          opacity: offset.interpolate({ inputRange: [-10, 0], outputRange: [1, 0], extrapolate: 'clamp' }) }]}>
          <SymbolIcon icon={pinned ? PinOff : Pin} symbol={pin.symbol} size={22} color={colors.onAccent} />
          <AppText numberOfLines={1} adjustsFontSizeToFit variant="caption" tone="onAccent"
            style={{ fontWeight: '600' }}>{pin.label}</AppText>
        </Animated.View>
        <Animated.View style={{ transform: [{ translateX: offset }] }}>{trigger}</Animated.View>
      </> : trigger}
    </View>
    {feedback}
  </View>
}

const styles = StyleSheet.create({
  inset: { marginHorizontal: space.sm },
  button: { flexDirection: 'row', alignItems: 'center' },
  swipe: { position: 'absolute', right: 0, top: 0, bottom: 0, width: actionWidth,
    alignItems: 'center', justifyContent: 'center', gap: space.xs },
})
