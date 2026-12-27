import { Download, PlayCircle } from 'lucide-react-native'
import type { ReactNode } from 'react'
import { Platform, StyleSheet, View } from 'react-native'
import type { Message } from '../../api/chat'
import { isIOS } from '../../platform/apple'
import { AppText, Spinner } from '../../ui/controls'
import { SymbolIcon } from '../../ui/platform'
import { useTheme } from '../../ui/theme'
import { previewSize } from './images'

export const attachmentStyles = StyleSheet.create({
  card: { maxWidth: '100%', gap: 6, paddingVertical: 6 },
  preview: { width: '100%', height: '100%', borderRadius: 12 },
})

// Keep the preview's dimensions while reading local bytes or fetching a live image.
export function AttachmentCard({ file, kind, width, subtitle, preview, busy, error, disabled }: {
  file: NonNullable<Message['attachment']>; kind: Message['kind']; width: number; subtitle: string
  preview?: ReactNode; busy?: boolean; error?: boolean; disabled?: boolean
}) {
  const { colors } = useTheme()
  const document = kind === 'file'
  // Web line clamping truncates the end even with ellipsizeMode="middle".
  const extension = document && Platform.OS === 'web' ? file.name.lastIndexOf('.') : -1
  return <>
    {preview && <View style={[previewSize(width, file, isIOS), { maxWidth: '100%' }]}>
      {preview}
      {kind === 'video' && !disabled && <View style={{ position: 'absolute', inset: 0, alignItems: 'center', justifyContent: 'center' }}>
        <PlayCircle size={40} color={colors.accent} fill={colors.surface} />
      </View>}
    </View>}
    <View style={{ flexDirection: 'row', gap: 8, alignItems: 'center', minHeight: document ? 44 : undefined }}>
      {document && <View testID="download-icon"
        style={{ width: 24, height: 24, flexShrink: 0, justifyContent: 'center', alignItems: 'center' }}>
        {busy ? <Spinner color={colors.accent} /> :
          <SymbolIcon icon={Download} symbol="arrow.down.circle" color={disabled ? colors.secondary : colors.accent} size={24} />}
      </View>}
      <View style={{ flexShrink: 1, minWidth: 0 }}>
        {extension > 0 ? <View style={{ flexDirection: 'row' }}>
          <AppText numberOfLines={1} variant="headline" tone="accent" style={{ flexShrink: 1, minWidth: 0 }}>
            {file.name.slice(0, extension)}
          </AppText>
          <AppText numberOfLines={1} variant="headline" tone="accent" style={{ flexShrink: 0, maxWidth: 96 }}>
            {file.name.slice(extension)}
          </AppText>
        </View> : <AppText numberOfLines={2} ellipsizeMode="middle" variant="headline"
            tone={disabled ? 'text' : 'accent'}>{file.name}</AppText>}
        <AppText variant="caption" tone={error ? 'danger' : 'secondary'}>{subtitle}</AppText>
      </View>
    </View>
  </>
}
