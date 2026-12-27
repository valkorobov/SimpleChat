import { useQuery } from '@tanstack/react-query'
import { Camera, CheckCircle, FileText, Mic, RotateCw, X } from 'lucide-react-native'
import { useContext, useState } from 'react'
import { Image, Platform, Pressable, View } from 'react-native'
import type { Chat } from '../../api/chat'
import { stickerPacks, uploads } from '../../api/media'
import { credentials } from '../../platform/credentials'
import { mediaCache } from '../../storage/media'
import { transferred, type Media } from '../../sync/media'
import { Action, AppText, IconButton, Spinner, StatusText } from '../../ui/controls'
import { layout, radius, space } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { ErrorText, LoadState, Note, Option } from '../groups/controls'
import { MediaOwner } from '../offline/MediaOwner'
import { Player } from './Player'
import { PrivateImage } from './PrivateImage'
import { bytes, media } from './strings'
import { useUpload } from './useUpload'

export function StickerImage({ id, size, version, label, pending }: {
  id: string; size: number; version?: number; label: string; pending?: boolean
}) {
  const access = useContext(MediaOwner)
  const path = '/stickers/' + encodeURIComponent(id) + (version ? '?v=' + version : '')
  const [failed, setFailed] = useState<string>()
  const fallback = <View aria-hidden
    style={{ width: size, maxWidth: '100%', minHeight: size, justifyContent: 'center' }}>
    <AppText variant="callout" style={{ textAlign: 'center' }}>{label}</AppText>
  </View>
  if (access) return <PrivateImage cacheKey={{ kind: 'sticker', stickerId: id, version }}
    sessionId={pending || access.readOnly ? undefined : access.owner.sessionId} path={path}
    fallback={fallback} style={{ width: size, height: size, maxWidth: '100%' }} />
  const uri = credentials.origin() + '/v1' + path
  if (failed === uri) return fallback
  return <Image aria-hidden source={{ uri }} resizeMode="contain" onError={() => setFailed(uri)}
    style={{ width: size, height: size, maxWidth: '100%' }} />
}

function useStickerPacks(sessionId: string) {
  const access = useContext(MediaOwner)
  return useQuery({
    queryKey: ['stickers', sessionId], enabled: !access?.readOnly,
    queryFn: async ({ signal }) => {
      const packs = await stickerPacks(sessionId, signal)
      if (!signal.aborted && access && access.owner.sessionId === sessionId) {
        await mediaCache.versions(access.owner, packs.items)
      }
      return packs
    },
    staleTime: 300_000, retry: false,
  })
}

export function useSticker(sessionId: string, id: string, pendingLabel?: string) {
  const { data, isPending } = useStickerPacks(sessionId)
  for (const pack of data?.items ?? []) {
    const sticker = pack.stickers.find(item => item.sticker_id === id)
    if (sticker) return { id, label: media.stickerName(sticker.label), version: pack.version }
  }
  // Retired stickers remain addressable even after leaving the active pack.
  return { id, pending: isPending, label: pendingLabel ? media.stickerName(pendingLabel) : media.sticker }
}

export function StickerPicker({ send, disabled = false }: { send: (media: Media) => void; disabled?: boolean }) {
  const { colors } = useTheme()
  const { session } = useChats()
  const { data, isPending, refetch } = useStickerPacks(session.session_id)
  if (!data) return <LoadState pending={isPending} retry={refetch} loading={media.loadingStickers} />
  if (!data.items.length) return <Note>{media.noStickers}</Note>
  return <View style={{ gap: 8 }}>
    {data.items.map(pack => <View key={pack.name}>
      <Note>{pack.name}</Note>
      <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 4 }}>
        {pack.stickers.map(sticker => <Pressable key={sticker.sticker_id} accessibilityRole="button"
          accessibilityLabel={media.stickerName(sticker.label)} disabled={disabled}
          onPress={() => send({ kind: 'sticker', sticker_id: sticker.sticker_id, label: sticker.label })}
          style={({ pressed }) => ({ padding: 6, borderRadius: 16, opacity: disabled ? .5 : 1,
            backgroundColor: pressed ? colors.sent : colors.surface })}>
          <StickerImage id={sticker.sticker_id} size={64} version={pack.version} label={sticker.label} />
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
  const problem = error && <View style={layout.row}>
    <View style={{ flex: 1 }}><ErrorText text={error} /></View>
    <IconButton label={media.dismissError} icon={X} symbol="xmark" onPress={upload.dismissError} />
  </View>
  if (!attempt) return problem || null
  const { file, kind, phase, issue } = attempt
  const ready = phase === 'ready'
  const { sent, percent } = transferred(attempt.sent, file.size)
  const status = kind === 'voice' && phase === 'rejected' ? 'Запись не прошла проверку. Запишите ещё раз.' :
    kind === 'voice' && phase === 'checking' ? 'Обрабатываем запись…' :
    kind === 'voice' && ready ? 'Запись готова к отправке' : issue ?? (phase === 'checking' ? media.checking : ready ? media.ready :
    phase === 'transfer' ? bytes(sent) + ' / ' + bytes(file.size) : media.preparing)
  const canSendOriginal = (kind === 'photo' || kind === 'video') && phase !== 'rejected'
  return <View style={{ gap: space.sm }}>
    {problem}
    <View style={[layout.row, { gap: space.sm }]}>
      {kind === 'photo' || kind === 'avatar'
        ? <Image aria-hidden source={{ uri: file.uri }}
            style={{ height: 52, width: 52, borderRadius: kind === 'avatar' ? 26 : radius.field }} />
        : kind === 'video' ? <View style={{ height: 64, width: 76 }}><Player source={{ uri: file.uri }} preview /></View>
        : kind === 'voice' ? <SymbolIcon icon={Mic} symbol="mic.fill" size={26} color={colors.accent} />
        : <SymbolIcon icon={FileText} symbol="doc" size={30} color={colors.text} />}
      <View style={{ flex: 1, minWidth: 0, gap: 2 }}>
        <AppText numberOfLines={2} ellipsizeMode="middle" variant="headline">{kind === 'voice' ? 'Голосовое сообщение' : file.name}</AppText>
        <AppText variant="caption" tone="secondary" style={{ fontVariant: ['tabular-nums'] }}>
          {phase === 'transfer' ? status : bytes(file.size)}
        </AppText>
      </View>
      <IconButton icon={X} symbol="xmark.circle.fill" label={kind === 'avatar' ? media.cancelAvatar :
        ready ? media.attached : media.remove} onPress={() => upload.clear()} />
    </View>
    {phase === 'transfer' ? <View accessible accessibilityRole="progressbar" accessibilityLabel={media.uploading}
      aria-valuemin={0} aria-valuemax={100} aria-valuenow={percent} aria-valuetext={media.percent(percent)}
      {...(Platform.OS === 'web' && { dataSet: { sc: 'upload' } })}
      style={{ height: 7, borderRadius: 4, borderWidth: 1, borderColor: colors.outline,
        backgroundColor: colors.surface, overflow: 'hidden' }}>
      <View style={{ height: '100%', width: `${percent}%`, backgroundColor: colors.accent }} />
    </View> : <View style={{ flexDirection: 'row', gap: space.sm, alignItems: 'center', flexWrap: 'wrap' }}>
      {ready && <SymbolIcon icon={CheckCircle} symbol="checkmark.circle.fill" size={18} color={colors.accent} />}
      {(phase === 'checking' || phase === 'preparing') && <Spinner color={colors.accent} />}
      {ready || issue
        ? <StatusText variant="callout" style={{ flexGrow: 1, flexShrink: 1 }}
            tone={issue ? 'danger' : 'secondary'}>{status}</StatusText>
        : <AppText variant="callout" style={{ flexGrow: 1, flexShrink: 1 }} tone="secondary">{status}</AppText>}
      {ready && canSendOriginal && <Original onPress={upload.original} />}
    </View>}
    {phase === 'failed' && <Action label={media.retry} icon={RotateCw} symbol="arrow.clockwise" onPress={upload.retry} />}
    {!ready && canSendOriginal && <Original onPress={upload.original} />}
    {kind === 'file' && (/^(image|video)\//i.test(file.mime) || /\.(jpe?g|heic|heif|png|webp|mov|mp4)$/i.test(file.name)) &&
      <AppText variant="caption" tone="secondary">{media.metadata}</AppText>}
  </View>
}

function Original({ onPress }: { onPress: () => void }) {
  const { colors } = useTheme()
  return <Pressable accessibilityRole="button" onPress={onPress}
    style={({ pressed }) => ({ minHeight: 44, justifyContent: 'center', borderRadius: radius.field,
      backgroundColor: pressed ? colors.pressed : 'transparent' })}>
    <AppText tone="accent" variant="callout" style={{ fontWeight: '600' }}>{media.original}</AppText>
  </Pressable>
}

export function AvatarEditor({ chat }: { chat?: Chat }) {
  const { session, reloadChats } = useChats()
  const upload = useUpload(chat, true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(false)
  const ready = upload.attempt?.phase === 'ready' && upload.attempt.ticket?.asset_id
  async function save() {
    if (!ready || busy) return
    setBusy(true)
    setError(false)
    try {
      await uploads(session.session_id, chat).avatar(ready)
      upload.clear(true)
      reloadChats()
    } catch { setError(true) } finally { setBusy(false) }
  }
  return <View style={{ gap: 8 }} pointerEvents={busy ? 'none' : 'auto'}>
    {!upload.attempt && <Option label={media.avatar} icon={Camera} symbol="camera" onPress={() => {
      setError(false)
      void upload.pick()
    }} />}
    <UploadCard upload={upload} />
    {error && <ErrorText text={media.failed} />}
    {ready && <Action label={media.saveAvatar} onPress={save} busy={busy} />}
  </View>
}
