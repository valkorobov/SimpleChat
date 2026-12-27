import { clock } from '../voice/model'
import { Image, Video } from 'lucide-react-native'
import { useContext, useEffect, useState } from 'react'
import { Pressable, View } from 'react-native'
import type { Chat, Message } from '../../api/chat'
import { mediaCache } from '../../storage/media'
import { AppText } from '../../ui/controls'
import { SymbolIcon } from '../../ui/platform'
import { useTheme } from '../../ui/theme'
import { AttachmentCard, attachmentStyles } from '../media/AttachmentCard'
import { attachmentKey } from '../media/images'
import { PrivateImage } from '../media/PrivateImage'
import { media } from '../media/strings'
import { savedAttachment, type PhotoSelection } from './content'
import { MediaOwner } from './MediaOwner'

// Check the index, without decoding a full-size image for each visible photo.
// Neither the preview nor the viewer is given a network source.
export function SavedAttachment({ row, chat, width, revision, open }: {
  row: Message; chat: Chat; width: number; revision: number; open: (target: PhotoSelection) => void
}) {
  const { colors } = useTheme()
  const access = useContext(MediaOwner)
  const full = attachmentKey(row, chat, 'photo')
  const token = access && full ? JSON.stringify([access.owner, full, revision]) : undefined
  const [present, setPresent] = useState<string>()
  useEffect(() => {
    if (!token || !access || !full) return
    const controller = new AbortController()
    void mediaCache.has(access.owner, full, controller.signal).then(available => {
      if (!controller.signal.aborted) setPresent(available ? token : undefined)
    }).catch(() => { /* The metadata remains visible when the local file is unavailable. */ })
    return () => controller.abort()
  }, [token])

  const available = !!token && present === token
  const details = savedAttachment(row, available)
  if (!details) return null
  const file = row.attachment
  if (file?.voice && file.duration) return <View style={attachmentStyles.card}>
    <AppText variant="headline">Голосовое сообщение · {clock(file.duration)}</AppText>
    <AppText variant="caption" tone="secondary">Для прослушивания нужна сеть</AppText>
  </View>
  if (!file) {
    const metadata = <View style={{ width: 128, maxWidth: '100%', minHeight: 128, justifyContent: 'center' }}>
      <AppText variant="callout" style={{ textAlign: 'center' }}>{details.title}</AppText>
      <AppText variant="caption" tone="secondary" style={{ textAlign: 'center' }}>{details.note}</AppText>
    </View>
    if (row.kind !== 'sticker' || !row.sticker_id) return metadata
    return <PrivateImage cacheKey={{ kind: 'sticker', stickerId: row.sticker_id }}
      testID={'offline-sticker-' + row.sticker_id} label={media.sticker}
      fallback={metadata} style={{ width: 128, height: 128, maxWidth: '100%' }} />
  }
  const preview = attachmentKey(row, chat, 'preview')
  const video = row.kind === 'video'
  const content = <AttachmentCard file={file} kind={row.kind} width={width} subtitle={details.note} disabled={!available}
    preview={preview && <PrivateImage cacheKey={preview} testID={'offline-preview-' + row.message_id}
      label={video ? media.video : media.photo} style={attachmentStyles.preview}
      fallback={<View style={[attachmentStyles.preview, {
        backgroundColor: colors.reaction, alignItems: 'center', justifyContent: 'center',
      }]}>
        <SymbolIcon icon={video ? Video : Image} symbol={video ? 'video' : 'photo'} color={colors.secondary} size={28} />
      </View>} />} />
  if (!full) return <View style={attachmentStyles.card}>{content}</View>
  // Keep the preview mounted while the index lookup completes. Only a
  // cached original turns its row into an actionable VoiceOver button.
  return <Pressable style={attachmentStyles.card} accessible={available} disabled={!available}
    testID={available ? 'offline-photo-' + row.message_id : undefined}
    accessibilityRole={available ? 'button' : undefined}
    accessibilityLabel={available ? media.open(file.name) : undefined}
    accessibilityValue={available ? { text: details.note } : undefined}
    onPress={available ? () => open({ membershipId: chat.membership_id, assetId: file.asset_id,
      messageId: row.message_id, revision }) : undefined}>
    {content}
  </Pressable>
}
