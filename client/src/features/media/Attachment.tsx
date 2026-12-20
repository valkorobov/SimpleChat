import { Download, PlayCircle, X } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { ActivityIndicator, Modal, Pressable, Text, View, useWindowDimensions } from 'react-native'
import { SafeAreaView } from 'react-native-safe-area-context'
import type { Message } from '../../api/chat'
import { isIPhone } from '../../platform/iphone'
import { api } from '../../api/transport'
import { download } from '../../platform/files'
import { IconButton } from '../../ui/controls'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { strings } from '../thread/strings'
import { Player } from './Player'
import { PrivateImage } from './PrivateImage'
import { bytes, media } from './strings'

export function Attachment({ row, sessionId, open, onLongPress, details }: {
  row: Message; sessionId: string; open: (id: string) => void; onLongPress?: () => void
  details?: string
}) {
  const { colors } = useTheme()
  const request = useRef<AbortController | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(false)
  const { width } = useWindowDimensions()
  useEffect(() => () => request.current?.abort(), [])
  const file = row.attachment
  if (!file) return null
  const document = row.kind === 'file'
  const size = isIPhone ? Math.min(320, Math.floor((width - 24) * .82) - 26)
    : Math.max(100, Math.min(280, Math.floor(width * .65) - 48))
  const ratio = file.height && file.width ? Math.max(.5, Math.min(1.25, file.height / file.width)) : .72
  const time = Math.round(file.duration ?? 0)
  const subtitle = bytes(file.size) + (time ? ' · ' + Math.floor(time / 60) + ':' + String(time % 60).padStart(2, '0') : '')
  return <Pressable accessibilityRole="button" onLongPress={onLongPress} disabled={busy} style={{ maxWidth: '100%', gap: 6, paddingVertical: 6 }}
    accessibilityActions={onLongPress ? [{ name: 'menu', label: strings.menu }] : undefined}
    onAccessibilityAction={event => { if (event.nativeEvent.actionName === 'menu') onLongPress?.() }}
    accessibilityLabel={document ? media.download(file.name) : media.open(file.name)}
    accessibilityValue={details ? { text: details + ', ' + (error ? media.unavailable : subtitle) } : undefined}
    onPress={async () => {
      if (!document) return open(row.message_id)
      setBusy(true)
      setError(false)
      const controller = new AbortController()
      request.current = controller
      try { await download(sessionId, row.message_id, file.name, controller.signal) }
      catch { setError(true) } finally { setBusy(false) }
    }}>
    {!document && file.has_preview && <View style={{ width: size, height: size * ratio, maxWidth: '100%' }}>
      <PrivateImage sessionId={sessionId} path={`/messages/${row.message_id}/attachment?variant=preview`}
        style={{ width: '100%', height: '100%', borderRadius: 12 }} />
      {row.kind === 'video' && <View style={{ position: 'absolute', inset: 0, alignItems: 'center', justifyContent: 'center' }}>
        <PlayCircle size={40} color={colors.accent} fill={colors.surface} />
      </View>}
    </View>}
    <View style={{ flexDirection: 'row', gap: 8, alignItems: 'center', minHeight: document ? 44 : undefined }}>
      {busy ? <ActivityIndicator color={colors.accent} /> : document && <Download color={colors.accent} size={22} />}
      <View style={{ flexShrink: 1 }}>
        <Text numberOfLines={2} style={{ fontSize: 16, fontWeight: '600', color: colors.accent }}>{file.name}</Text>
        <Text style={{ fontSize: 13, color: colors.secondary }}>{error ? media.unavailable : subtitle}</Text>
      </View>
    </View>
  </Pressable>
}

export function Viewer({ id, hidden }: { id: string; hidden: boolean }) {
  const { thread, session, show } = useChats()
  const { colors } = useTheme()
  const row = thread.messages.find(item => item.message_id === id && !item.deleted_at && item.attachment)
  useEffect(() => { if (!row) show(null) }, [row, show])
  if (!row) return null
  return <Modal visible onRequestClose={() => show(null)}>
    <SafeAreaView style={{ flex: 1, backgroundColor: colors.canvas }}>
      {!hidden && <View style={{ flexDirection: 'row', alignItems: 'center', paddingHorizontal: 16, gap: 8 }}>
        <Text numberOfLines={1} style={{ color: colors.text, flex: 1, fontSize: 16 }}>{row.attachment?.name}</Text>
        <IconButton icon={X} label={ru.close} onPress={() => show(null)} />
      </View>}
      {!hidden && <View style={{ flex: 1 }}>
        {row.kind === 'video' ? <Player source={api.mediaSource(session.session_id, id)} />
          : <PrivateImage sessionId={session.session_id} path={`/messages/${id}/attachment?variant=content`}
            style={{ width: '100%', height: '100%' }} />}
      </View>}
      {!hidden && !!row.text && <Text style={{ color: colors.text, fontSize: 16, padding: 16 }}>{row.text}</Text>}
    </SafeAreaView>
  </Modal>
}
