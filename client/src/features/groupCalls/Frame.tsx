import { ChevronLeft, Minimize2, X } from 'lucide-react-native'
import { type ReactNode, useEffect, useState } from 'react'
import { AppState, Modal, Platform, ScrollView, StyleSheet, View } from 'react-native'
import { SafeAreaView } from 'react-native-safe-area-context'
import type { Audience } from '../../api/groupCalls'
import { AppText, IconButton } from '../../ui/controls'
import { layout, space } from '../../ui/metrics'
import { Menu } from '../../ui/platform'
import { useTheme } from '../../ui/theme'

export const audience: Record<Audience, string> = {
  members: 'Только участники группы', accounts: 'Пользователи SimpleChat', guests: 'Включая гостей без аккаунта',
}

export function elapsed(start: string, now: number) {
  const seconds = Math.max(0, Math.floor((now - Date.parse(start)) / 1000))
  const pad = (n: number) => String(n).padStart(2, '0')
  return (seconds >= 3600 ? Math.floor(seconds / 3600) + ':' : '') + pad(Math.floor(seconds / 60) % 60) + ':' + pad(seconds % 60)
}

export function Duration({ start }: { start: string }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const clock = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(clock)
  }, [])
  return <AppText variant="caption" tone="secondary" style={{ fontVariant: ['tabular-nums'] }}>{elapsed(start, now)}</AppText>
}

export function Frame({ title, children, close, back, stage, compact, subtitle, footer }: {
  title: string; children: ReactNode; close: () => void; back?: () => void
  stage?: boolean; compact?: boolean; subtitle?: ReactNode; footer?: ReactNode
}) {
  const { colors, reduceMotion } = useTheme()
  const web = Platform.OS === 'web'
  // The native modal is a separate presentation above Gate's privacy cover.
  const [hidden, hide] = useState(!web && AppState.currentState !== 'active')
  useEffect(() => {
    if (web) return
    const subscription = AppState.addEventListener('change', state => hide(state !== 'active'))
    return () => subscription.remove()
  }, [web])
  const panel = <View {...(web && stage && { dataSet: { sc: 'room-stage' } })}
    accessibilityElementsHidden={hidden}
    style={{ flex: web ? undefined : 1, minHeight: 0, backgroundColor: colors.canvas }}>
    <View {...(web && { dataSet: { sc: 'dialog-header' } })}
      style={[layout.row, { borderBottomWidth: 1, borderColor: colors.divider, padding: space.sm, paddingLeft: space.lg }]}>
      {back && <IconButton label="Назад" icon={ChevronLeft} symbol="chevron.backward" onPress={back} />}
      <View style={{ flex: 1, minWidth: 0 }}>
        <AppText accessibilityRole="header" variant="title" numberOfLines={1}>{title}</AppText>
        {subtitle}
      </View>
      <IconButton label={compact ? 'Свернуть звонок' : 'Закрыть'} icon={compact ? Minimize2 : X}
        symbol={compact ? 'chevron.down' : 'xmark'} onPress={close} />
    </View>
    <ScrollView key={title} keyboardShouldPersistTaps="handled" automaticallyAdjustKeyboardInsets
      style={{ minHeight: 0, flexShrink: 1 }} contentContainerStyle={{ padding: stage ? space.sm : space.lg, gap: space.md }}>
      {children}
    </ScrollView>
    {footer && <View style={{ borderTopWidth: 1, borderColor: colors.divider, padding: space.sm }}>{footer}</View>}
  </View>
  if (web) return <Menu title={title} page={title} onBack={back ?? close} onClose={close}>{panel}</Menu>
  return <Modal animationType={reduceMotion ? 'none' : 'slide'} onRequestClose={back ?? close}>
    <SafeAreaView style={{ flex: 1, backgroundColor: colors.canvas }}>
      {panel}
      {hidden && <View accessibilityViewIsModal style={[StyleSheet.absoluteFill, { backgroundColor: colors.canvas }]} />}
    </SafeAreaView>
  </Modal>
}
