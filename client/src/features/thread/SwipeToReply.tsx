import { Reply } from 'lucide-react-native'
import { useRef, useState, type ReactNode } from 'react'
import { Animated, View, type GestureResponderEvent } from 'react-native'
import { isIOS } from '../../platform/apple'
import { layout } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { useTheme } from '../../ui/theme'
import { replySwipe, replyThreshold } from './replySwipe'

const frame = { flexShrink: 1, maxWidth: '100%', overflow: 'hidden', justifyContent: 'center' } as const

// Let nested links, attachment buttons and UIKit's context menu handle taps
// and holds. Take the responder only after a deliberate horizontal movement.
export function SwipeToReply({ children, reply }: { children: ReactNode; reply?: () => void }) {
  if (reply) return <Swipe reply={reply}>{children}</Swipe>
  // Preserve iOS line wrapping (including the timestamp) when the same
  // row is shown without a gesture, e.g. before the session is verified.
  return isIOS ? <View style={frame}><View>{children}</View></View> : children
}

function Swipe({ children, reply }: { children: ReactNode; reply: () => void }) {
  const { colors, reduceMotion } = useTheme()
  const start = useRef<{ x: number; y: number; time: number } | null>(null)
  const [offset] = useState(() => new Animated.Value(0))

  function phase({ nativeEvent: { pageX, pageY, touches } }: GestureResponderEvent) {
    const point = start.current
    if (!point || touches.length > 1) return 'cancel'
    return replySwipe(point.x, pageX - point.x, pageY - point.y)
  }
  function move(event: GestureResponderEvent) {
    if (phase(event) === 'cancel') start.current = null
    const dx = start.current ? event.nativeEvent.pageX - start.current.x : 0
    offset.setValue(Math.max(-replyThreshold - 12, Math.min(dx, 0)))
  }
  function reset() {
    start.current = null
    if (reduceMotion) return offset.setValue(0)
    Animated.timing(offset, { toValue: 0, duration: 150, useNativeDriver: true }).start()
  }
  return <View style={frame}
    onStartShouldSetResponderCapture={({ nativeEvent: { pageX, pageY, timestamp, touches } }) => {
      start.current = touches.length === 1 ? { x: pageX, y: pageY, time: timestamp } : null
      return false
    }}
    onMoveShouldSetResponderCapture={event => {
      if (!start.current || event.nativeEvent.timestamp - start.current.time > 350) return false
      const direction = phase(event)
      if (direction === 'cancel') start.current = null
      return direction === 'drag' || direction === 'commit'
    }}
    onResponderGrant={move}
    onResponderMove={move}
    onResponderRelease={event => {
      const commit = phase(event) === 'commit'
      reset()
      if (commit) reply()
    }}
    onResponderTerminate={reset}>
    <Animated.View pointerEvents="none" aria-hidden style={[layout.icon, {
      position: 'absolute', right: 6, backgroundColor: colors.accent,
      opacity: offset.interpolate({ inputRange: [-replyThreshold, -replyThreshold + 1, 0],
        outputRange: [1, .45, 0], extrapolate: 'clamp' }),
    }]}>
      <SymbolIcon icon={Reply} symbol="arrowshape.turn.up.left" size={20} color={colors.onAccent} />
    </Animated.View>
    <Animated.View style={{ transform: [{ translateX: offset }] }}>{children}</Animated.View>
  </View>
}
