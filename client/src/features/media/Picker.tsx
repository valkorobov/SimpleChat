import { useQuery } from '@tanstack/react-query'
import { Camera, FileText, RotateCw, X } from 'lucide-react-native'
import { useState } from 'react'
import { ActivityIndicator, Image, Pressable, Text, View } from 'react-native'
import type { Chat } from '../../api/chat'
import { stickerPacks, uploads } from '../../api/media'
import { credentials } from '../../platform/credentials'
import type { Media } from '../../sync/media'
import { Action, IconButton } from '../../ui/controls'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { ErrorText, LoadState, Note, Option } from '../groups/controls'
import { Player } from './Player'
import { bytes, media } from './strings'
import { useUpload } from './useUpload'

function StickerImage({ id, size, version }: { id: string; size: number; version?: number }) {
  const uri = credentials.origin() + '/v1/stickers/' + encodeURIComponent(id) + (version ? '?v=' + version : '')
  return <Image source={{ uri }} resizeMode="contain" style={{ width: size, height: size, maxWidth: '100%' }} />
}

function useStickerPacks(sessionId: string) {
  return useQuery({
    queryKey: ['stickers', sessionId], queryFn: ({ signal }) => stickerPacks(sessionId, signal),
    staleTime: 300_000, retry: false,
  })
}

export function StickerBubble({ id, sessionId }: { id: string; sessionId: string }) {
  const { data } = useStickerPacks(sessionId)
  const pack = data?.items.find(item => item.stickers.some(value => value.sticker_id === id))
  return <StickerImage id={id} size={128} version={pack?.version} />
}

export function StickerPicker({ send }: { send: (media: Media) => void }) {
  const { colors } = useTheme()
  const { session } = useChats()
  const { data, isPending, refetch } = useStickerPacks(session.session_id)
  if (!data) return <LoadState pending={isPending} retry={refetch} />
  if (!data.items.length) return <Note>{media.noStickers}</Note>
  return <View style={{ gap: 8 }}>
    {data.items.map(pack => <View key={pack.name}>
      <Note>{pack.name}</Note>
      <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 4 }}>
        {pack.stickers.map(sticker => <Pressable key={sticker.sticker_id} accessibilityRole="button"
          accessibilityLabel={media.stickerName(sticker.label)}
          onPress={() => send({ kind: 'sticker', sticker_id: sticker.sticker_id, label: sticker.label })}
          style={({ pressed }) => ({ padding: 6, borderRadius: 16, backgroundColor: pressed ? colors.sent : colors.surface })}>
          <StickerImage id={sticker.sticker_id} size={64} version={pack.version} />
        </Pressable>)}
      </View>
    </View>)}
  </View>
}

export function UploadCard({ upload }: { upload: ReturnType<typeof useUpload> }) {
  const { colors } = useTheme()
  const { attempt, error, replacement } = upload
  if (replacement) return <View style={{ gap: 8 }}>
    <Note>{media.replace} {replacement.name}</Note>
    <View style={{ flexDirection: 'row', gap: 8, flexWrap: 'wrap' }}>
      <Action label={media.replaceAction} onPress={() => upload.replace(true)} />
      <Action label={media.cancel} onPress={() => upload.replace(false)} />
    </View>
  </View>
  if (!attempt) return error ? <ErrorText text={error} /> : null
  const { file, kind, status, failed, ready } = attempt
  return <View style={{ gap: 6 }}>
    {!!error && <ErrorText text={error} />}
    <View style={{ flexDirection: 'row', gap: 8, alignItems: 'center' }}>
      {kind === 'photo' || kind === 'avatar'
        ? <Image source={{ uri: file.uri }} style={{ height: 56, width: 56, borderRadius: kind === 'avatar' ? 28 : 10 }} />
        : kind === 'video' ? <View style={{ height: 80, width: 96 }}><Player source={{ uri: file.uri }} /></View>
        : <FileText size={28} color={colors.accent} />}
      <View style={{ flex: 1 }}>
        <Text numberOfLines={1} style={{ color: colors.text, fontSize: 16, fontWeight: '600' }}>{file.name}</Text>
        <Text accessibilityLiveRegion="polite" style={{ color: failed ? colors.danger : colors.secondary, fontSize: 14 }}>
          {status}{ready ? ' · ' + bytes(file.size) : ''}
        </Text>
      </View>
      {failed ? <IconButton icon={RotateCw} label={media.retry} onPress={upload.retry} />
        : !ready && !attempt.originalOnly && <ActivityIndicator color={colors.accent} />}
      <IconButton icon={X} label={kind === 'avatar' ? media.cancelAvatar : media.remove} onPress={() => upload.clear()} />
    </View>
    {(kind === 'photo' || kind === 'video') && <>
      <Pressable accessibilityRole="button" onPress={upload.original} style={{ minHeight: 44, justifyContent: 'center' }}>
        <Text style={{ color: colors.accent, fontSize: 15 }}>{media.original}</Text>
      </Pressable>
      <Note>{media.metadata}</Note>
    </>}
    {kind === 'file' && /^(image|video)\//.test(file.mime) && <Note>{media.metadata}</Note>}
  </View>
}

export function AvatarEditor({ chat, saved }: { chat?: Chat; saved?: (assetId: string) => void }) {
  const { session, reloadChats } = useChats()
  const upload = useUpload(chat, true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(false)
  const ready = upload.attempt?.ready && upload.attempt.ticket?.asset_id
  async function save() {
    if (!ready || busy) return
    setBusy(true)
    setError(false)
    try {
      await uploads(session.session_id, chat).avatar(ready)
      saved?.(ready)
      upload.clear(true)
      reloadChats()
    } catch { setError(true) } finally { setBusy(false) }
  }
  return <View style={{ gap: 8 }} pointerEvents={busy ? 'none' : 'auto'}>
    {!upload.attempt && <Option label={media.avatar} icon={Camera} onPress={upload.pick} />}
    <UploadCard upload={upload} />
    {error && <ErrorText text={media.failed} />}
    {ready && <Action label={media.saveAvatar} onPress={save} busy={busy} />}
  </View>
}
