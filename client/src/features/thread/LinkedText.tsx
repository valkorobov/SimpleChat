import { useRef } from 'react'
import { Alert, Linking, Platform, Text } from 'react-native'
import { useTheme } from '../../ui/theme'
import type { MessagePart } from './links'
import { strings } from './strings'

export function LinkedText({ parts, onLongPress }: { parts: MessagePart[]; onLongPress?: () => void }) {
  const { colors: { accent } } = useTheme()
  return <>{parts.map((part, index) => {
    if (part.kind === 'text') return part.text
    if (part.kind === 'mention') {
      return <Text key={index} style={{ color: accent, fontWeight: '600' }}>{part.text}</Text>
    }
    if (Platform.OS === 'web') {
      return <a key={index} href={part.href} tabIndex={0} target="_blank" rel="noopener noreferrer"
        style={{ color: accent, textDecoration: 'underline', overflowWrap: 'anywhere' }}>{part.text}</a>
    }
    return <NativeLink key={index + ':' + part.href} href={part.href} text={part.text} color={accent}
      onLongPress={onLongPress} />
  })}</>
}

function NativeLink({ href, text, color, onLongPress }: {
  href: string; text: string; color: string; onLongPress?: () => void
}) {
  // A virtual Text's press rectangle can span the whole paragraph. A horizontal
  // drag inside it must still cancel the tap, even if the list never scrolls.
  const start = useRef<{ x: number; y: number } | null>(null)
  return <Text accessibilityRole="link" style={{ color, textDecorationLine: 'underline' }}
    onResponderGrant={({ nativeEvent: { pageX, pageY, touches } }) => {
      start.current = touches.length === 1 ? { x: pageX, y: pageY } : null
    }}
    onResponderMove={({ nativeEvent: { pageX, pageY, touches } }) => {
      const point = start.current
      if (point && (touches.length > 1 || Math.hypot(pageX - point.x, pageY - point.y) > 10)) start.current = null
    }}
    onLongPress={() => {
      if (start.current) onLongPress?.()
      start.current = null
    }}
    onPress={async ({ nativeEvent }) => {
      // Accessibility activations can arrive without a touch sequence.
      if (nativeEvent.touches && !start.current) return
      try {
        await Linking.openURL(href)
      } catch {
        Alert.alert(strings.linkFailed)
      }
    }}>{text}</Text>
}
