import { Pin, PinOff } from 'lucide-react-native'
import { useEffect, useRef, useState, type ReactNode } from 'react'
import { ActivityIndicator, Animated, Platform, Pressable, Text, View,
  type GestureResponderEvent, type ViewInstance } from 'react-native'
import type { Chat } from '../api/chat'
import { chatCommands } from '../api/groups'
import { useTheme } from '../ui/theme'
import { useChats } from './chatContext'
import { canPin, pinSwipe } from './conversationList'
import { useGroupTask } from './groups/controls'
import { groups } from './groups/strings'

type Start = { x: number; y: number; pinned: boolean }
const actionWidth = 108

export function ChatRowButton({ item, select, children }: {
  item: Chat; select: (chat: Chat) => void; children: ReactNode
}) {
  const { colors, reduceMotion } = useTheme()
  const { chat, session, show } = useChats()
  const { busy, run, feedback } = useGroupTask()
  const active = chat?.membership_id === item.membership_id
  const pinned = !!item.pinned_at
  const pinLabel = pinned ? groups.unpin : groups.pin
  const Icon = pinned ? PinOff : Pin
  const row = useRef<ViewInstance>(null)
  const start = useRef<Start | null>(null)
  const [offset] = useState(() => new Animated.Value(0))
  const swipe = Platform.OS === 'ios' && canPin(item)
  const menu = () => {
    start.current = null
    show({ rowMembershipId: item.membership_id })
  }
  const toggle = () => {
    if (!busy && canPin(item)) {
      void run(() => chatCommands(session.session_id, item).preferences({ pinned: !pinned }))
    }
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
      if (movement(event) === 'commit') toggle()
      reset()
    },
    onResponderTerminate: reset,
  } : {}
  const button = <Pressable ref={row} testID={'chat-row-' + item.chat_id}
    onPress={() => select(item)} onLongPress={menu}
    accessibilityRole="button" accessibilityState={{ selected: active, busy }}
    accessibilityActions={[{ name: 'menu', label: groups.chatInfo },
      ...(canPin(item) ? [{ name: 'pin', label: pinLabel }] : [])]}
    onAccessibilityAction={({ nativeEvent: { actionName } }) => {
      if (actionName === 'menu') menu()
      if (actionName === 'pin') toggle()
    }}
    style={({ pressed }) => ({
      flexDirection: 'row', alignItems: 'center', gap: 12, padding: 12,
      backgroundColor: pressed ? colors.pressed : active ? colors.selected : colors.surface,
    })}>
    {children}
    {busy && <ActivityIndicator color={colors.accent} />}
  </Pressable>

  return <View style={{ marginHorizontal: 8 }}>
    <View {...handlers} style={{ borderRadius: 16, overflow: 'hidden' }}>
      {swipe ? <>
        <View pointerEvents="none" accessibilityElementsHidden style={{ position: 'absolute', right: 0,
          top: 0, bottom: 0, width: actionWidth, alignItems: 'center', justifyContent: 'center', gap: 4,
          backgroundColor: colors.accent }}>
          <Icon color={colors.onAccent} size={22} />
          <Text numberOfLines={1} adjustsFontSizeToFit style={{ color: colors.onAccent, fontWeight: '600' }}>
            {pinLabel}
          </Text>
        </View>
        <Animated.View style={{ transform: [{ translateX: offset }] }}>{button}</Animated.View>
      </> : button}
    </View>
    {feedback}
  </View>
}
