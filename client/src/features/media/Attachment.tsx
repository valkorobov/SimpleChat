import { Download, PlayCircle } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { Platform, Pressable, View, type ViewInstance, type ViewProps } from 'react-native'
import type { Message } from '../../api/chat'
import { isIOS, isIPad } from '../../platform/apple'
import { download } from '../../platform/files'
import { AppText, Spinner } from '../../ui/controls'
import { SymbolIcon } from '../../ui/platform'
import { nativeActions } from '../../ui/interactions'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { attachmentKey } from './images'
import { PrivateImage } from './PrivateImage'
import { bytes, media } from './strings'

export function Attachment({ row, sessionId, open, onLongPress, details, menu }: {
  row: Message; sessionId: string; open: (id: string) => void; onLongPress?: () => void
  details?: string
  menu?: Pick<ViewProps, 'accessibilityActions' | 'onAccessibilityAction'>
}) {
  const { colors } = useTheme()
  const request = useRef<AbortController | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(false)
  const { chat, detailWidth: width, onMenuVisible } = useChats()
  const button = useRef<ViewInstance>(null)
  useEffect(() => () => request.current?.abort(), [])
  const file = row.attachment
  if (!file) return null
  const document = row.kind === 'file'
  // Web line clamping truncates the end even with ellipsizeMode="middle".
  const extension = document && Platform.OS === 'web' ? file.name.lastIndexOf('.') : -1
  const size = isIOS ? Math.min(320, Math.floor((width - 24) * .82) - 26)
    : Math.max(100, Math.min(280, Math.floor(width * .65) - 48))
  const ratio = file.height && file.width ? Math.max(.5, Math.min(1.25, file.height / file.width)) : .72
  const time = Math.round(file.duration ?? 0)
  const subtitle = busy ? media.downloading : error ? media.downloadFailed :
    bytes(file.size) + (time ? ' · ' + Math.floor(time / 60) + ':' + String(time % 60).padStart(2, '0') : '')
  return <Pressable ref={button} accessibilityRole="button" onLongPress={nativeActions ? undefined : onLongPress} disabled={busy}
    aria-busy={busy}
    style={{ maxWidth: '100%', gap: 6, paddingVertical: 6 }}
    {...menu}
    accessibilityLabel={document ? media.download(file.name) : media.open(file.name)}
    accessibilityValue={details ? { text: details + ', ' + subtitle } : undefined}
    onPress={async () => {
      if (!document) return open(row.message_id)
      if (request.current) return
      setBusy(true)
      setError(false)
      const controller = new AbortController()
      request.current = controller
      const shareId = 'share:' + row.message_id
      try {
        await download(sessionId, row.message_id, file.name, controller.signal,
          isIPad ? () => {
            onMenuVisible(shareId, true)
            return button.current?.getBoundingClientRect()
          } : undefined)
      } catch {
        if (!controller.signal.aborted) setError(true)
      } finally {
        if (isIPad) onMenuVisible(shareId, false)
        request.current = null
        if (!controller.signal.aborted) setBusy(false)
      }
    }}>
    {!document && file.has_preview && <View style={{ width: size, height: size * ratio, maxWidth: '100%' }}>
      <PrivateImage sessionId={sessionId} path={`/messages/${row.message_id}/attachment?variant=preview`}
        cacheKey={attachmentKey(row, chat, 'preview')}
        style={{ width: '100%', height: '100%', borderRadius: 12 }} />
      {row.kind === 'video' && <View style={{ position: 'absolute', inset: 0, alignItems: 'center', justifyContent: 'center' }}>
        <PlayCircle size={40} color={colors.accent} fill={colors.surface} />
      </View>}
    </View>}
    <View style={{ flexDirection: 'row', gap: 8, alignItems: 'center', minHeight: document ? 44 : undefined }}>
      {document && <View testID="download-icon"
        style={{ width: 24, height: 24, flexShrink: 0, justifyContent: 'center', alignItems: 'center' }}>
        {busy ? <Spinner color={colors.accent} /> :
          <SymbolIcon icon={Download} symbol="arrow.down.circle" color={colors.accent} size={24} />}
      </View>}
      <View style={{ flexShrink: 1, minWidth: 0 }}>
        {extension > 0 ? <View style={{ flexDirection: 'row' }}>
          <AppText numberOfLines={1} variant="headline" tone="accent" style={{ flexShrink: 1, minWidth: 0 }}>
            {file.name.slice(0, extension)}
          </AppText>
          <AppText numberOfLines={1} variant="headline" tone="accent" style={{ flexShrink: 0, maxWidth: 96 }}>
            {file.name.slice(extension)}
          </AppText>
        </View> : <AppText numberOfLines={2} ellipsizeMode="middle" variant="headline" tone="accent">{file.name}</AppText>}
        <AppText variant="caption" tone={error ? 'danger' : 'secondary'}>{subtitle}</AppText>
      </View>
    </View>
  </Pressable>
}
