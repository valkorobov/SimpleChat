import { useContext, useRef, type ReactNode } from 'react'
import { Alert, Linking, Platform, Text } from 'react-native'
import { ActionGroup } from '../../ui/controls'
import { target, typography } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import { ChatContext } from '../chatContext'
import { credentials } from '../../platform/credentials'
import { roomLink, roomLinks } from '../../platform/roomPath'
import type { MessagePart } from './links'
import { strings } from './strings'

type Link = Extract<MessagePart, { kind: 'link' }>

function standalone(parts: MessagePart[], index: number) {
  const before = parts[index - 1]
  const after = parts[index + 1]
  return parts[index]?.kind === 'link' &&
    (!before || /\n[ \t]*$/.test(before.text) || (index === 1 && !before.text.trim())) &&
    (!after || /^[ \t]*\r?\n/.test(after.text) || (index === parts.length - 2 && !after.text.trim()))
}

function webLink(part: Link, index: number, color: string, separate: boolean) {
  const room = roomLink(part.href, credentials.origin())
  return <a key={index} href={part.href} tabIndex={0} target="_blank" rel="noopener noreferrer"
    onClick={room ? event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button !== 0) return
      event.preventDefault()
      roomLinks.set(room)
    } : undefined}
    style={{ color, textDecoration: 'underline', overflowWrap: 'anywhere',
      ...(separate && {
        minHeight: target, minWidth: target, boxSizing: 'border-box',
        paddingBlock: (target - typography.body.lineHeight) / 2,
      }) }}>{part.text}</a>
}

function MentionLink({ text, profileId, color, onLongPress }: {
  text: string; profileId: string; color: string; onLongPress?: () => void
}) {
  const open = useContext(ChatContext)?.show
  return <Text style={{ color, fontWeight: '600' }}
    {...(open && { accessibilityRole: 'button' as const, onLongPress, onPress: () => open({ profileId }) })}>
    {text}
  </Text>
}

export function LinkedText({ parts, onLongPress, readOnly }: {
  parts: MessagePart[]; onLongPress?: () => void; readOnly?: boolean
}) {
  const { colors: { accent } } = useTheme()
  const content: ReactNode[] = []
  for (let index = 0; index < parts.length; index++) {
    const part = parts[index]
    if (part.kind === 'text') content.push(part.text)
    else if (part.kind === 'mention') {
      content.push(!readOnly && part.accountId
        ? <MentionLink key={index} text={part.text} profileId={part.accountId} color={accent} onLongPress={onLongPress} />
        : <Text key={index} style={{ color: accent, fontWeight: '600' }}>{part.text}</Text>)
    } else if (readOnly) {
      content.push(<Text key={index} style={{ color: accent, textDecorationLine: 'underline' }}>{part.text}</Text>)
    } else if (Platform.OS !== 'web') {
      content.push(<NativeLink key={index + ':' + part.href} href={part.href} text={part.text} color={accent}
        onLongPress={onLongPress} />)
    } else if (!standalone(parts, index)) {
      content.push(webLink(part, index, accent, false))
    } else {
      // Preserve the actual line breaks for selection and copying. Only group
      // adjacent links on their own lines, leaving prose and blank lines alone.
      const start = index
      const links: ReactNode[] = [webLink(part, index, accent, true)]
      while (standalone(parts, index + 2) && /^[ \t]*\r?\n[ \t]*$/.test(parts[index + 1].text)) {
        links.push(parts[index + 1].text)
        index += 2
        links.push(webLink(parts[index] as Link, index, accent, true))
      }
      content.push(<ActionGroup key={start} inline>{links}</ActionGroup>)
    }
  }
  return <>{content}</>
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
        const room = roomLink(href, credentials.origin())
        if (room) roomLinks.set(room)
        else await Linking.openURL(href)
      } catch {
        Alert.alert(strings.linkFailed)
      }
    }}>{text}</Text>
}
