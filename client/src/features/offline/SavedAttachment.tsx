import { useContext, useEffect, useState } from 'react'
import { Pressable, useWindowDimensions, View } from 'react-native'
import type { Chat, Message } from '../../api/chat'
import { mediaCache } from '../../storage/media'
import { AppText } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { attachmentKey } from '../media/images'
import { PrivateImage } from '../media/PrivateImage'
import { media } from '../media/strings'
import { savedAttachment, type PhotoSelection } from './content'
import { MediaOwner } from './MediaOwner'

// Check the index, without decoding a full-size image for each visible photo.
// Neither the preview nor the viewer is given a network source.
export function SavedAttachment({ row, chat, revision, open }: {
  row: Message; chat: Chat; revision: number; open: (target: PhotoSelection) => void
}) {
  const { width } = useWindowDimensions()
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
  const metadata = <View style={{ paddingVertical: space.xs }}>
    <AppText variant="headline" tone={available ? 'accent' : 'text'} numberOfLines={2}>{details.title}</AppText>
    <AppText variant="caption" tone="secondary">{details.note}</AppText>
  </View>
  if (row.kind === 'sticker' && row.sticker_id) return <PrivateImage
    cacheKey={{ kind: 'sticker', stickerId: row.sticker_id }} testID={'offline-sticker-' + row.sticker_id}
    label={media.sticker} fallback={metadata} style={{ width: 128, height: 128, maxWidth: '100%' }} />
  const file = row.attachment
  const preview = attachmentKey(row, chat, 'preview')
  const size = Math.min(300, Math.floor((width - 24) * .82) - 26)
  const ratio = file?.width && file.height ? Math.max(.5, Math.min(1.25, file.height / file.width)) : .72
  const content = <>
    {preview && <PrivateImage cacheKey={preview} testID={'offline-preview-' + row.message_id}
      label={row.kind === 'video' ? media.video : media.photo} fallback={<></>}
      style={{ width: size, height: size * ratio, maxWidth: '100%', borderRadius: 12 }} />}
    {metadata}
  </>
  if (!full || !file) return content
  // Keep the preview mounted while the index lookup completes. Only a
  // cached original turns its row into an actionable VoiceOver button.
  return <Pressable accessible={available} disabled={!available}
    testID={available ? 'offline-photo-' + row.message_id : undefined}
    accessibilityRole={available ? 'button' : undefined}
    accessibilityLabel={available ? media.open(file.name) : undefined}
    accessibilityValue={available ? { text: details.note } : undefined}
    onPress={available ? () => open({ membershipId: chat.membership_id, assetId: file.asset_id,
      messageId: row.message_id, revision }) : undefined}>
    {content}
  </Pressable>
}
