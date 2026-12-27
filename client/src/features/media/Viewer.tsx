import { stopPlayback } from '../voice/model'
import { StatusBar } from 'expo-status-bar'
import { ChevronDown, ChevronUp, RotateCw, X, ZoomIn, ZoomOut } from 'lucide-react-native'
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { AppState, Modal, Platform, ScrollView, StyleSheet, View, useWindowDimensions, type ScrollViewInstance,
  type ViewInstance } from 'react-native'
import { SafeAreaView } from 'react-native-safe-area-context'
import type { Chat, Message } from '../../api/chat'
import { api } from '../../api/transport'
import { fitPhoto } from '../../sync/media'
import { Action, AppText, IconButton } from '../../ui/controls'
import { layout, space, target } from '../../ui/metrics'
import { Panel } from '../../ui/platform'
import { ru } from '../../ui/strings'
import { DarkSurface, useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { local } from '../offline/content'
import { LinkedText } from '../thread/LinkedText'
import { messageParts } from '../thread/links'
import { dayLabel, strings, timeLabel } from '../thread/strings'
import { attachmentKey } from './images'
import { Player } from './Player'
import { PrivateImage } from './PrivateImage'
import { bytes, media } from './strings'

type Visual = Message & { attachment: NonNullable<Message['attachment']> }
type Display = {
  row: Visual
  chat: Chat
  accountId: string
  close: () => void
  live?: { sessionId: string; reload: () => void }
}

// WebKit needs tabIndex to scroll by keyboard. Keep the region role stable,
// otherwise React Native Web replaces the element and reloads the photo.
function scrollRegion(label: string, scrollable: boolean) {
  return { role: 'region', tabIndex: scrollable ? 0 : undefined, accessibilityLabel: label } as const
}

export function Viewer({ id, hidden }: { id: string; hidden: boolean }) {
  useLayoutEffect(() => stopPlayback(), [])
  const { thread, show, chat, session, reloadChats } = useChats()
  const item = thread.getContextMessage(id) ?? thread.messages.find(message => message.message_id === id)
  const row = !thread.locked && item && item.chat_id === chat?.chat_id && !item.deleted_at && item.attachment &&
    (item.kind === 'photo' || item.kind === 'video') ? { ...item, attachment: item.attachment } : undefined
  const close = useCallback(() => show(null), [show])
  useEffect(() => { if (!row) close() }, [row, close])
  if (!row || !chat) return null
  return <Frame row={row} chat={chat} close={close} hidden={hidden} accountId={session.profile.account_id}
    live={{ sessionId: session.session_id, reload: reloadChats }} />
}

// The reader has no chat context. Its photo viewer cannot play a stream,
// request a file, or follow a link in the caption.
export function SavedViewer(props: Omit<Display, 'live'>) {
  const [hidden, setHidden] = useState(AppState.currentState !== 'active')
  useEffect(() => {
    const sub = AppState.addEventListener('change', state => setHidden(state !== 'active'))
    return () => sub.remove()
  }, [])
  if (props.row.kind !== 'photo' || props.row.deleted_at || props.row.chat_id !== props.chat.chat_id) return null
  return <Frame {...props} hidden={hidden} />
}

function Frame({ hidden, ...display }: Display & { hidden: boolean }) {
  const { row, close } = display
  const { reduceMotion } = useTheme()
  return <Modal visible presentationStyle="fullScreen" onRequestClose={close}
    accessibilityLabel={row.kind === 'photo' ? media.photoViewer : media.videoViewer}
    supportedOrientations={['portrait', 'landscape']}
    animationType={!display.live || reduceMotion || Platform.OS === 'web' ? 'none' : 'fade'}>
    <StatusBar style="light" />
    <SafeAreaView style={styles.backdrop} accessibilityViewIsModal onAccessibilityEscape={close}
      {...(Platform.OS === 'web' && { dataSet: { sc: 'viewer' } })}>
      {!hidden && <DarkSurface><Content key={row.attachment.asset_id} {...display} /></DarkSurface>}
    </SafeAreaView>
  </Modal>
}

function Content({ row, chat, accountId, close, live }: Display) {
  const { reduceMotion } = useTheme()
  const [error, setError] = useState(false)
  const [zoomed, setZoomed] = useState(false)
  const [area, setArea] = useState({ width: 0, height: 0 })
  const scroll = useRef<ScrollViewInstance>(null)
  const browser = useRef<ViewInstance>(null)
  const { attachment: file, message_id: id } = row
  const author = row.sender_id === accountId ? strings.me : row.author?.display_name
  const date = Date.parse(row.created_at)
  const photo = row.kind === 'photo'
  const dimensions = fitPhoto(area.width, area.height, file.width && file.height ? file.width / file.height : 0)
  const reload = live?.reload
  const onFailure = useCallback((denied = false) => {
    if (denied && reload) { close(); reload() }
    else setError(true)
  }, [close, reload])

  function zoom() {
    if (Platform.OS === 'web') {
      setZoomed(!zoomed)
      return
    }
    const scale = zoomed ? 1 : 2
    const width = area.width / scale
    const height = area.height / scale
    scroll.current?.scrollResponderZoomTo({
      x: (dimensions.width - width) / 2, y: (dimensions.height - height) / 2, width, height,
      animated: !reduceMotion,
    })
  }
  useLayoutEffect(() => {
    if (Platform.OS !== 'web' || !browser.current) return
    const node = browser.current as unknown as HTMLElement
    node.scrollLeft = (node.scrollWidth - node.clientWidth) / 2
    node.scrollTop = (node.scrollHeight - node.clientHeight) / 2
  }, [zoomed, area])

  const scale = Platform.OS === 'web' && zoomed ? 2 : 1
  const scaled = { width: dimensions.width * scale, height: dimensions.height * scale }
  const image = photo && !!area.width && <PrivateImage sessionId={live?.sessionId} label={media.photo}
    cacheKey={attachmentKey(row, chat, 'photo')}
    path={`/messages/${id}/attachment?variant=content`} onFailure={onFailure} style={scaled} />
  // Give the retry panel its intrinsic height first. The caption scrolls in the
  // remaining space, with an outer scroll fallback for very short windows.
  const webError = Platform.OS === 'web' && error
  return <View style={[styles.stage, webError && { overflow: 'scroll' }]}>
    <View style={[layout.row, styles.toolbar]}>
      <Panel floating><IconButton icon={X} symbol="xmark" label={ru.close} onPress={close} /></Panel>
      <View style={styles.group}>
        <AppText variant="headline" numberOfLines={1}>{author ?? file.name}</AppText>
        <AppText variant="caption" tone="secondary" numberOfLines={1}>
          {dayLabel(date)} · {timeLabel(date)}
        </AppText>
      </View>
      {photo && !error ? <Panel floating>
        <IconButton icon={zoomed ? ZoomOut : ZoomIn} symbol={zoomed ? 'minus.magnifyingglass' : 'plus.magnifyingglass'}
          label={zoomed ? media.zoomOut : media.zoom} onPress={zoom} />
      </Panel> : <View style={{ width: target }} />}
    </View>
    <View style={webError ? { flexGrow: 1 } : styles.stage} testID="media-viewer" onLayout={({ nativeEvent: { layout } }) => {
      setArea(previous => previous.height === layout.height && previous.width === layout.width
        ? previous : { width: layout.width, height: layout.height })
    }}>
      {error ? <View style={styles.error}>
        <AppText accessibilityRole="alert" style={{ textAlign: 'center' }}>{live ? media.unavailable : local.missing}</AppText>
        {live && <Action icon={RotateCw} symbol="arrow.clockwise" label={media.retryOpen}
          onPress={() => { setZoomed(false); setError(false) }} />}
      </View> : !photo && live ? <Player source={api.mediaSource(live.sessionId, id)} onFailure={onFailure} />
        : Platform.OS === 'web' ? <View ref={browser} testID="photo-pan" style={styles.pan}
          {...scrollRegion(media.pan, zoomed)}>
          <View style={[styles.canvas, scaled]}>
            {image}
          </View>
        </View> : <ScrollView ref={scroll} style={styles.stage} minimumZoomScale={1} maximumZoomScale={4}
          centerContent contentContainerStyle={dimensions} contentInsetAdjustmentBehavior="never" showsHorizontalScrollIndicator={false}
          showsVerticalScrollIndicator={false} scrollEventThrottle={32}
          onScroll={event => setZoomed((event.nativeEvent.zoomScale ?? 1) > 1.01)}>
          {image}
        </ScrollView>}
    </View>
    <Caption row={row} constrained={webError} readOnly={!live} />
  </View>
}

function Caption({ row, constrained, readOnly }: { row: Visual; constrained: boolean; readOnly: boolean }) {
  const { height, fontScale } = useWindowDimensions()
  const [expanded, setExpanded] = useState(false)
  const [length, setLength] = useState(0)
  const [viewport, setViewport] = useState(0)
  const limit = Math.min(height * .15, Math.ceil(45 * fontScale))
  const long = length > limit + 1
  const scrollable = viewport > 0 && length > viewport + 1
  return <View style={[styles.details, constrained && { flexShrink: 1 }]}>
    <View style={{ flexDirection: 'row', gap: space.sm, alignItems: 'center' }}>
      <AppText accessibilityLabel={media.file + ' ' + row.attachment.name}
        style={{ flexShrink: 1 }} tone="secondary" numberOfLines={1} ellipsizeMode="middle" variant="caption">
        {row.attachment.name}
      </AppText>
      <AppText variant="caption" tone="secondary">{bytes(row.attachment.size)}</AppText>
      {long && <Panel floating><IconButton icon={expanded ? ChevronDown : ChevronUp}
        symbol={expanded ? 'chevron.down' : 'chevron.up'}
        label={expanded ? media.collapse : media.expand} onPress={() => setExpanded(!expanded)} /></Panel>}
    </View>
    {!!row.text && <ScrollView style={[{ flexGrow: 0, maxHeight: expanded ? height * .38 : limit },
      constrained && { minHeight: Math.min(limit, target) }]}
      {...(Platform.OS === 'web' && scrollRegion(media.caption, scrollable))}
      onLayout={Platform.OS === 'web' ? event => setViewport(event.nativeEvent.layout.height) : undefined}
      onContentSizeChange={(_, h) => setLength(h)}>
      <AppText selectable={!readOnly}>{readOnly ? row.text : <LinkedText parts={messageParts(row.text, row.mentions)} />}</AppText>
    </ScrollView>}
  </View>
}

const styles = StyleSheet.create({
  backdrop: { flex: 1, backgroundColor: '#000000' },
  toolbar: { paddingHorizontal: space.lg, paddingVertical: space.sm },
  group: { flex: 1, minWidth: 0, alignItems: 'center' },
  stage: { flex: 1, minHeight: 0 },
  pan: { flex: 1, overflow: 'scroll' },
  canvas: { minWidth: '100%', minHeight: '100%', alignItems: 'center', justifyContent: 'center' },
  details: { gap: space.xs, paddingVertical: space.md, paddingHorizontal: space.xl },
  error: { flexGrow: 1, alignItems: 'center', justifyContent: 'center', gap: space.lg, padding: space.md },
})
