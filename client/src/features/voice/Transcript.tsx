import { ChevronUp, TextQuote } from 'lucide-react-native'
import { useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type RefObject } from 'react'
import { Platform, Pressable, StyleSheet, View, type ViewInstance } from 'react-native'
import type { Message } from '../../api/chat'
import type { Transcriptions } from '../../sync/transcription'
import { AppText, StatusText } from '../../ui/controls'
import { getCopyText } from '../../ui/interactions'
import { space, target } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { intersect } from '../thread/geometry'

type Viewport = RefObject<ViewInstance | null>

const status = {
  checking: 'Проверяем…',
  queued: 'В очереди',
  running: 'Расшифровываем…',
  failed: 'Не удалось расшифровать',
  limited: 'Слишком много запросов. Проверим позже.',
  no_speech: 'Речь не распознана',
  absent: 'Расшифровка не найдена',
  unavailable: 'Расшифровка недоступна',
  offline: 'Не удалось получить расшифровку',
}

function Action({ label, press }: { label: string; press: () => void }) {
  const { colors } = useTheme()
  return <Pressable onPress={press} accessibilityRole="button" accessibilityLabel={label}
    style={({ pressed }) => [styles.action, pressed && { backgroundColor: colors.pressed }]}>
    <AppText variant="callout" tone="accent" style={styles.label}>{label}</AppText>
  </Pressable>
}

function TextResult({ text, onExpand }: { text: string; onExpand: () => void }) {
  const [full, setFull] = useState(false)
  const [copied, setCopied] = useState<string>()
  const copy = getCopyText()
  // Keep the first render small even for five minutes of speech. Do not cut
  // a surrogate pair; the clipboard always gets the unabridged plain text.
  const preview = useMemo(() => [...text].slice(0, 180).join(''), [text])
  const long = text.length > preview.length
  return <>
    <AppText selectable>{long && !full ? preview.trimEnd() + '…' : text}</AppText>
    <AppText variant="caption" tone="secondary">Автоматическая расшифровка, возможны ошибки</AppText>
    {long && <Action label={full ? 'Показать меньше' : 'Показать полностью'} press={() => {
      if (!full) onExpand()
      setFull(!full)
    }} />}
    {copy && <Action label="Копировать текст" press={() => {
      void copy(text).then(() => setCopied('Скопировано'), () => setCopied('Не удалось скопировать'))
    }} />}
    {copied && <StatusText variant="caption" tone="secondary">{copied}</StatusText>}
  </>
}

function Panel({ reader, online, viewport, onExpand }: {
  reader: ReturnType<Transcriptions['reader']>; online: boolean; viewport?: Viewport; onExpand: () => void
}) {
  const { colors } = useTheme()
  const node = useRef<ViewInstance>(null)
  const value = useSyncExternalStore(reader.subscribe, reader.get, reader.get)
  const active = online && !!viewport
  useLayoutEffect(() => {
    if (!active) return
    return reader.attach(() => {
      if (!node.current || !viewport.current) return false
      if (Platform.OS === 'web' && document.visibilityState !== 'visible') return false
      const area = intersect(node.current.getBoundingClientRect(), viewport.current.getBoundingClientRect())
      return area.bottom > area.top && area.right > area.left
    })
  }, [reader, active, viewport])
  const label = value ? 'Свернуть расшифровку' : 'Расшифровать'
  const hint = online ? 'На сервере SimpleChat' : 'Нужно подключение к сети'
  const retry = value?.state === 'offline' || value?.state === 'absent' || (value?.state === 'failed' && value.retry)
  return <View style={styles.panel} collapsable={false} ref={node}>
    <Pressable accessibilityRole="button" accessibilityLabel={label} accessibilityHint={!value ? hint : undefined}
      accessibilityState={{ expanded: !!value }} disabled={!value && !active}
      onPress={value ? reader.close : reader.open}
      style={({ pressed }) => [styles.toggle, pressed && { backgroundColor: colors.pressed }]}>
      <SymbolIcon icon={value ? ChevronUp : TextQuote} symbol={value ? 'chevron.up' : 'text.quote'}
        size={18} color={online ? colors.accent : colors.secondary} />
      <View style={styles.title}>
        <AppText variant="callout" tone={online ? 'accent' : 'secondary'} style={styles.label}>{label}</AppText>
        {!value && <AppText variant="caption" tone="secondary">{hint}</AppText>}
      </View>
    </Pressable>
    {value && !online && <AppText variant="caption" tone="secondary">{hint}</AppText>}
    {value && active && (value.state === 'ready' ? <TextResult text={value.text} onExpand={onExpand} /> : <>
      <StatusText variant="callout">{status[value.state]}</StatusText>
      {(value.state === 'queued' || value.state === 'running') &&
        <AppText variant="caption" tone="secondary">Можно вернуться позже</AppText>}
      {!!retry && <Action label="Повторить" press={reader.open} />}
    </>)}
  </View>
}

export function Transcript({ row, viewport, onExpand }: { row: Message; viewport?: Viewport; onExpand: () => void }) {
  const { chat, transcriptions, canTranscribe } = useChats()
  const chatId = chat?.chat_id
  const membership = chat?.membership_id
  const reader = useMemo(() => transcriptions && chatId === row.chat_id && membership
    ? transcriptions.reader({ chat_id: chatId, membership_id: membership }, row.message_id) : undefined,
  [transcriptions, chatId, membership, row.chat_id, row.message_id])
  return reader && <Panel reader={reader} online={canTranscribe} viewport={viewport} onExpand={onExpand} />
}

const styles = StyleSheet.create({
  panel: { width: 228, maxWidth: '100%', gap: space.xs },
  toggle: { flexDirection: 'row', alignItems: 'center', gap: space.sm, minHeight: target, borderRadius: space.sm },
  title: { flexShrink: 1 },
  label: { fontWeight: '600', flexShrink: 1 },
  action: { justifyContent: 'center', minHeight: target, alignSelf: 'flex-start', borderRadius: space.sm },
})
