import { useEffect, useRef, useState } from 'react'
import { Pressable, type ViewInstance, type ViewProps } from 'react-native'
import type { Message } from '../../api/chat'
import { isIPad } from '../../platform/apple'
import { VoicePlayer } from '../voice/VoicePlayer'
import { download } from '../../platform/files'
import { nativeActions } from '../../ui/interactions'
import { useChats } from '../chatContext'
import { attachmentKey } from './images'
import { PrivateImage } from './PrivateImage'
import { fileDetails, media } from './strings'
import { AttachmentCard, attachmentStyles } from './AttachmentCard'

export function Attachment({ row, sessionId, open, onLongPress, details, menu }: {
  row: Message; sessionId: string; open: (id: string) => void; onLongPress?: () => void
  details?: string
  menu?: Pick<ViewProps, 'accessibilityActions' | 'onAccessibilityAction'>
}) {
  const request = useRef<AbortController | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(false)
  const { chat, detailWidth: width, onMenuVisible } = useChats()
  const button = useRef<ViewInstance>(null)
  useEffect(() => () => request.current?.abort(), [])
  const file = row.attachment
  if (!file) return null
  if (row.kind === 'file' && file.voice === true && file.mime === 'audio/mp4' && file.duration &&
      file.duration >= 1 && file.duration <= 300 && file.size <= 4 * 1024 * 1024) {
    return <VoicePlayer source={{ sessionId, messageId: row.message_id }} duration={file.duration}
      waveform={file.waveform} details={details} menu={menu} onLongPress={nativeActions ? undefined : onLongPress} />
  }
  const document = row.kind === 'file'
  const subtitle = busy ? media.downloading : error ? media.downloadFailed : fileDetails(file)
  return <Pressable ref={button} accessibilityRole="button" onLongPress={nativeActions ? undefined : onLongPress} disabled={busy}
    aria-busy={busy}
    style={attachmentStyles.card}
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
    <AttachmentCard file={file} kind={row.kind} width={width} subtitle={subtitle}
      busy={busy} error={error} preview={document || !file.has_preview ? undefined :
        <PrivateImage sessionId={sessionId} path={`/messages/${row.message_id}/attachment?variant=preview`}
          cacheKey={attachmentKey(row, chat, 'preview')} style={attachmentStyles.preview} />} />
  </Pressable>
}
