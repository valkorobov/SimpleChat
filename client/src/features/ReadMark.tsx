import { Check, CheckCheck } from 'lucide-react-native'
import { Platform, useWindowDimensions } from 'react-native'
import type { OutgoingStatus } from '../sync/read'
import { useTheme } from '../ui/theme'
import { strings } from './thread/strings'

// Match the two glyphs' footprint so a live receipt never reflows a message.
// The parent already includes the status in its accessible description.
export function ReadMark({ status }: { status: OutgoingStatus }) {
  const { colors } = useTheme()
  const { fontScale } = useWindowDimensions()
  const size = Math.min(24, Math.round(18 * Math.max(1, fontScale)))
  const sent = status === 'sent'
  const Icon = sent ? Check : CheckCheck
  const icon = <Icon aria-hidden size={size} strokeWidth={2.5} color={sent ? colors.secondary : colors.accent} />
  return Platform.OS === 'web'
    ? <span aria-hidden title={strings[status]} style={{ display: 'flex' }}>{icon}</span>
    : icon
}
