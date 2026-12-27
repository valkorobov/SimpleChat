import { Alert, Pressable, useWindowDimensions } from 'react-native'
import { AppText, Spinner } from '../../ui/controls'
import { space, target } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import { useChatPane } from '../chatContext'
import { local } from './content'
import type { LocalAccess } from './Local'

export function explainOffline(access: LocalAccess) {
  Alert.alert('Нет соединения', 'До проверки доступа чаты можно только читать. ' +
    local.checked(access.saved?.checkedAt ?? access.snapshot.checkedAt) + '.', [
    { text: 'Закрыть', style: 'cancel' },
    { text: local.retry, onPress: access.retry },
  ])
}

// Automatic retries continue between individual requests. Keep the indicator
// mounted through the backoff so the title never jumps or flashes.
export function Connection({ compact = false }: { compact?: boolean }) {
  const { colors } = useTheme()
  const pane = useChatPane()
  const { fontScale, width } = useWindowDimensions()
  const cached = 'local' in pane ? pane.local : undefined
  if (!('local' in pane) && !pane.reconnecting) return null
  return <Pressable testID="offline-retry" accessibilityRole="button"
    accessibilityLabel={cached ? local.offline : local.connecting}
    accessibilityValue={cached ? { text: local.checked(cached.snapshot.checkedAt) } : undefined}
    accessibilityHint={local.retry} onPress={'local' in pane ? pane.local.retry : pane.reloadChats}
    style={{ flexDirection: 'row', justifyContent: 'center', alignItems: 'center',
      minWidth: target, height: target, gap: space.xs }}>
    <Spinner color={colors.secondary} />
    {!compact && width >= 360 && fontScale <= 1.2 &&
      <AppText variant="caption" tone="secondary" numberOfLines={1}>{local.connecting}</AppText>}
  </Pressable>
}
