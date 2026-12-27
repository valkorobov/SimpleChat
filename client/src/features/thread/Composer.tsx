import { ArrowUp, FileUp, Maximize2, Paperclip, Smile } from 'lucide-react-native'
import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState, useSyncExternalStore, type ComponentRef } from 'react'
import { AppState, Platform, Pressable, ScrollView, StyleSheet, Text, TextInput, View, useWindowDimensions,
  type ScrollViewInstance, type ViewInstance } from 'react-native'
import { AnnouncementsActive, AppText, IconButton, multilinePrompt } from '../../ui/controls'
import { layout, radius, space, typography } from '../../ui/metrics'
import { Panel, SymbolIcon } from '../../ui/platform'
import { ComposerField } from '../../ui/tablet'
import { PhoneSheet } from '../../ui/Sheet'
import { useTheme } from '../../ui/theme'
import { isIOS, isIPad } from '../../platform/apple'
import type { Media } from '../../sync/media'
import type { Draft } from '../../sync/mentions'
import { useChats } from '../chatContext'
import { groups } from '../groups/strings'
import { AttachButton } from '../media/AttachButton'
import { StickerPicker, UploadCard } from '../media/Picker'
import { media } from '../media/strings'
import { useCallInProgress } from '../calls'
import { useVoiceRecorder } from '../voice/useVoiceRecorder'
import { VoiceButton, VoicePanel } from '../voice/VoiceControls'
import { useUpload } from '../media/useUpload'
import { useMentions } from './Mentions'
import { ReplyPreview, replyAuthor } from './Quote'
import { revealCaret } from './revealCaret'
import { inlineInput, inputLimits } from './geometry'
import { strings } from './strings'

const web = Platform.OS === 'web'
const LINE_HEIGHT = typography.body.lineHeight
type WebKey = Pick<KeyboardEvent, 'key' | 'isComposing' | 'shiftKey' | 'keyCode' | 'repeat'>

export type ComposerProps = {
  getDraft: () => Draft
  subscribeDraft: (notify: () => void) => () => void
  onDraft: (value: Draft) => void
  onSend: (media?: Media) => boolean | Promise<boolean>
}

export function BlockedComposer() {
  const { colors } = useTheme()
  return <AppText tone="secondary" style={{ textAlign: 'center', backgroundColor: colors.surface, padding: space.lg }}>
    {groups.noSending}
  </AppText>
}

// Reserve the same row as an empty iOS composer. No input, responder,
// picker, draft subscription or keyboard command exists before verification.
export function ReadOnlyComposer({ available = 0, width, blocked }: {
  available?: number; width?: number; blocked?: boolean
}) {
  const { colors } = useTheme()
  const screen = useWindowDimensions()
  if (blocked) return <BlockedComposer />
  const line = LINE_HEIGHT * screen.fontScale
  const inline = inlineInput(width || screen.width, available, line)
  const inset = inline && { paddingVertical: inline.inset }
  const { minHeight } = inline ?? inputLimits(available || screen.height, line, 0)
  return <View testID="offline-composer" accessible accessibilityRole="text" accessibilityLabel={strings.readOnly}
    pointerEvents="none" style={[styles.phoneFooter, inset]}>
    <View style={[styles.content, inline && styles.horizontal]}>
      <Panel floating style={[styles.row, inset, inline && { flex: 1 }]}>
        <View style={layout.icon}>
          <SymbolIcon icon={Paperclip} symbol="plus" color={colors.placeholder} size={22} />
        </View>
        <View style={styles.field}>
          <Text numberOfLines={1} adjustsFontSizeToFit style={[styles.input, {
            minHeight, paddingVertical: inline?.padding ?? 11, color: colors.placeholder,
          }]}>{strings.readOnly}</Text>
        </View>
        <View style={layout.icon}>
          <SymbolIcon icon={Smile} symbol="face.smiling" color={colors.placeholder} size={22} />
        </View>
        <View style={[layout.icon, { backgroundColor: colors.disabled }]}>
          <SymbolIcon icon={ArrowUp} symbol="arrow.up" size={22} bold color={colors.onDisabled} />
        </View>
      </Panel>
    </View>
  </View>
}

export function Composer({ getDraft, subscribeDraft, onDraft, onSend, active, available, onChoosing }: ComposerProps & {
  active: boolean
  available: number
  onChoosing: (open: boolean) => void
}) {
  const draft = useSyncExternalStore(subscribeDraft, getDraft, getDraft)
  const { colors } = useTheme()
  const { fontScale, height: screenHeight } = useWindowDimensions()
  const input = useRef<ComponentRef<typeof TextInput>>(null)
  const footer = useRef<ViewInstance>(null)
  const tray = useRef<ViewInstance>(null)
  const trayScroll = useRef<ScrollViewInstance>(null)
  const [sizes, setSizes] = useState({ outside: 0, tray: 0 })
  const [picking, setPicking] = useState(false)
  const [focused, setFocused] = useState(false)
  const [stickers, setStickers] = useState(false)
  const [trayHeight, setTrayHeight] = useState(0)
  const [expanded, setExpanded] = useState(false)
  const restoreFocus = useRef(false)
  const { chat, detailWidth, session, thread, typing, voiceEnabled, online, leaveVoice } = useChats()
  const call = useCallInProgress()
  const { reply, replyId, replyFocus, canReply, onCancelReply } = thread
  const lastFocus = useRef(replyFocus)
  const unavailable = !!replyId && (!canReply || !reply || 'deleted_at' in reply)
  const [recording, setRecording] = useState(false)
  const upload = useUpload(chat, false, active && !recording)
  const { attempt } = upload
  const voiceUpload = attempt?.kind === 'voice'
  const voiceTarget = useRef<typeof replyId>(undefined)
  const voice = useVoiceRecorder({
    leaveVoice, uploading: voiceUpload,
    identity: JSON.stringify([session.session_id, chat?.membership_id, replyId]),
    available: active && voiceEnabled && !!chat && !chat.blocked && !unavailable && !attempt &&
      !upload.replacement && !expanded && !stickers,
    interrupt: !active || call,
    online,
    begin: () => { if (chat) typing.stop(chat) },
    commit: clip => {
      voiceTarget.current = replyId
      upload.voice(clip.file)
    },
  })
  useLayoutEffect(() => { setRecording(voice.busy) }, [voice.busy])
  const limit = attempt && !voiceUpload ? 1024 : 4096
  const label = attempt && !voiceUpload ? media.caption : strings.composer
  const length = Array.from(draft.text).length
  const over = length > limit
  const disabled = voice.busy || unavailable || (over && !voiceUpload) || !!upload.replacement || (attempt ? attempt.phase !== 'ready' : !draft.text.trim())
  const counter = length >= limit * .9
  // The web label occupies 18 of the 22 px previously used for input padding.
  // Its click target and the textarea together keep the same six-line budget.
  const labelHeight = web ? typography.caption.lineHeight : 0
  const spaceForInput = (available || screenHeight) - sizes.outside + labelHeight
  const line = LINE_HEIGHT * fontScale
  const inline = isIOS ? inlineInput(detailWidth, available, line) : undefined
  const limits = inline ?? inputLimits(spaceForInput, line, sizes.tray)
  const { maxTray } = limits
  const minHeight = limits.minHeight - labelHeight
  const maxHeight = limits.maxHeight - labelHeight
  const inputStyle = { minHeight, maxHeight, paddingVertical: inline?.padding ?? (22 - labelHeight) / 2 }
  const inset = inline && { paddingVertical: inline.inset }
  const mentions = useMentions(draft, onDraft, input)
  const membership = chat?.membership_id
  const chatId = chat?.chat_id
  useLayoutEffect(() => {
    if (!active || !membership || !chatId) return
    return () => typing.stop({ chat_id: chatId, membership_id: membership })
  }, [typing, active, membership, chatId])

  const suggestions = !voice.busy && !attempt && !stickers && !upload.error && mentions.suggestions
  const hasTray = !!(replyId || stickers || (attempt && !voiceUpload) || upload.error || upload.replacement || suggestions)
  const choosing = !!(voice.busy || picking || expanded || stickers || (suggestions && mentions.hasMatches) || upload.replacement)
  const canSendWithKeyboard = active && !choosing && !disabled
  useLayoutEffect(() => { onChoosing(choosing) }, [choosing, onChoosing])
  const composing = useRef(false)
  const stickerButton = useRef<ViewInstance>(null)

  // Wait until the browser has restored the menu trigger or UIKit has finished
  // dismissing its menu. Restoring a draft on navigation must not steal focus.
  useLayoutEffect(() => {
    if (!active || !replyId || lastFocus.current === replyFocus) return
    const frame = requestAnimationFrame(() => {
      lastFocus.current = replyFocus
      trayScroll.current?.scrollTo({ y: 0, animated: false })
      input.current?.focus()
    })
    return () => cancelAnimationFrame(frame)
  }, [active, replyId, replyFocus])

  function cancelReply() {
    if (voice.pending()) return
    onCancelReply()
    input.current?.focus()
  }

  useEffect(() => {
    if (!web || !input.current) return
    const node = input.current as unknown as HTMLTextAreaElement
    const start = () => { composing.current = true }
    const end = () => { composing.current = false }
    node.addEventListener('compositionstart', start)
    node.addEventListener('compositionend', end)
    node.addEventListener('blur', end)
    return () => {
      node.removeEventListener('compositionstart', start)
      node.removeEventListener('compositionend', end)
      node.removeEventListener('blur', end)
    }
  }, [])
  const dismissTray = useEffectEvent((event: KeyboardEvent) => {
    if (event.key !== 'Escape' || event.repeat || event.isComposing || composing.current || event.keyCode === 229) return
    if (event.target instanceof Element && event.target.closest('dialog,nav,[role="navigation"]')) return
    if (stickers) {
      setStickers(false)
      stickerButton.current?.focus()
    } else if (upload.replacement) {
      upload.replace(false)
      input.current?.focus()
    } else if (suggestions) {
      mentions.dismiss()
      input.current?.focus()
    } else if (replyId && !picking) cancelReply()
  })
  useEffect(() => {
    if (!web || !active || !hasTray) return
    const escape = (event: KeyboardEvent) => dismissTray(event)
    window.addEventListener('keydown', escape, true)
    return () => window.removeEventListener('keydown', escape, true)
  }, [active, hasTray])

  function measure() {
    if (inline || !input.current || !footer.current) return
    const height = input.current.getBoundingClientRect().height
    const total = footer.current.getBoundingClientRect().height
    if (!height || !total) return
    // Measure the actual padding, controls and counter together. Only the space
    // outside the text field changes its budget, so a keystroke needs no state update.
    const extra = Math.ceil(tray.current?.getBoundingClientRect().height ?? 0)
    const outside = Math.max(0, Math.round(total - height) - (extra ? extra + space.sm : 0))
    if (outside !== sizes.outside || extra !== sizes.tray) setSizes({ outside, tray: extra })
  }

  // scrollHeight includes the current box height. Reset it before measuring deletions.
  function resizeWeb(reflow = false) {
    if (Platform.OS !== 'web' || !input.current) return
    const node = input.current as unknown as HTMLTextAreaElement
    node.style.height = 'auto'
    node.style.height = Math.min(maxHeight, Math.max(minHeight, node.scrollHeight)) + 'px'
    if (reflow && !composing.current) revealCaret(node)
  }

  useLayoutEffect(resizeWeb, [draft.text, minHeight, maxHeight])

  function sendMedia(value: Media, clear: () => void) {
    const sent = onSend(value)
    if (typeof sent === 'boolean') {
      if (sent) clear()
    } else void sent.then(ok => { if (ok) clear() })
  }

  const submitted = useRef<string | undefined>(undefined)
  const autoSend = useEffectEvent(() => {
    if (!active || unavailable || !attempt?.ticket || attempt.kind !== 'voice' || attempt.phase !== 'ready') return
    const id = attempt.ticket.asset_id
    if (submitted.current === id || voiceTarget.current !== replyId) return
    submitted.current = id
    submit()
  })
  useEffect(() => { autoSend() }, [active, unavailable, attempt?.phase, attempt?.ticket?.asset_id])

  function submit() {
    if (disabled || voice.pending()) return
    if (attempt) {
      if (attempt.phase !== 'ready' || !attempt.ticket || attempt.kind === 'avatar') return
      sendMedia({ kind: attempt.kind, asset_id: attempt.ticket.asset_id, name: voiceUpload ? 'Голосовое сообщение' : attempt.file.name }, () => upload.clear(true))
    } else void onSend()
    if (!voiceUpload) input.current?.focus()
  }

  const stickerPicker = stickers && <StickerPicker disabled={unavailable} send={value => {
    sendMedia(value, () => setStickers(false))
  }} />
  const trayLimit = suggestions && !replyId ? Math.min(144, maxTray) : maxTray
  const canExpand = isIOS && !!(suggestions || stickers)
  // Give a large handle up to half the row, leaving the editor its usual
  // 320 pt minimum after the outer margins and gap. The counter needs its own space.
  const wideHandle = inline && suggestions && !counter && fontScale > 1.15

  return (
    <View ref={footer} collapsable={false} onLayout={measure} style={web ? styles.webFooter : [styles.phoneFooter, inset]}>
      <View style={[styles.content, inline && styles.horizontal]}>
        {voiceUpload && <View style={{ alignSelf: 'flex-end', width: inline ? '42%' : 310, maxWidth: '100%',
          backgroundColor: colors.sent, borderRadius: radius.panel, padding: space.sm }}>
          <UploadCard upload={upload} />
        </View>}
        {hasTray && <View ref={tray} collapsable={false} onLayout={measure} accessibilityElementsHidden={expanded}
          style={[styles.tray, inline && styles.sideTray,
            wideHandle && { width: '50%', maxWidth: detailWidth - 320 - 20 - space.sm }, canExpand && styles.expandable,
            { maxHeight: maxTray, backgroundColor: colors.surface }]}>
          <ScrollView ref={trayScroll} keyboardShouldPersistTaps="handled"
            onContentSizeChange={canExpand ? (_, height) => setTrayHeight(height) : undefined}
            style={{ maxHeight: trayLimit }}
            contentContainerStyle={[!suggestions && styles.trayContent, !!replyId && styles.withReply, inset]}>
            {replyId && chat && <ReplyPreview quote={reply}
              author={replyAuthor(reply, session.profile.account_id, chat)} cancel={cancelReply}
              sendWithoutReply={isIOS && !voice.busy && !!draft.text.trim() && !over && !attempt ? () => {
                cancelReply()
                void onSend()
              } : undefined} />}
            {suggestions || <AnnouncementsActive.Provider value={active && !expanded}>
              {!voiceUpload && <UploadCard upload={upload} />}{stickerPicker}
            </AnnouncementsActive.Provider>}
          </ScrollView>
          {canExpand && trayHeight > trayLimit && <IconButton icon={Maximize2} symbol="arrow.up.left.and.arrow.down.right"
            label={stickers ? strings.expandStickers : strings.expandMentions} onPress={() => {
              restoreFocus.current = !!input.current?.isFocused()
              input.current?.blur()
              setExpanded(true)
            }} />}
        </View>}
        {expanded && <ExpandedTray title={stickers ? media.stickers : strings.mentionPicker}
          onDismiss={() => {
            setExpanded(false)
            if (restoreFocus.current && active && AppState.currentState === 'active') input.current?.focus()
          }}>{active && (suggestions || stickerPicker)}</ExpandedTray>}
        {!!voice.notice && <AppText accessibilityLiveRegion="polite" variant="caption" tone="secondary">
          {voice.notice}
        </AppText>}
        {counter && !voice.busy && (
          <AppText nativeID={web ? 'message-limit' : undefined} accessibilityLiveRegion="polite" variant="caption" tone={over ? 'danger' : 'secondary'}
            {...(inline && { adjustsFontSizeToFit: true, numberOfLines: 1 })}
            style={[styles.counter, inline && styles.sideCounter]}>
            {over ? strings.overLimit(length - limit) : `${length} / ${limit}`}
          </AppText>
        )}
        <Panel nativeID={web ? 'message-bar' : undefined} floating style={[styles.row, inset, inline && { flex: 1 },
          web && { borderColor: over ? colors.danger : colors.outline },
          web && focused && [layout.focus, { outlineColor: colors.focus }]]}>
          <View pointerEvents={voice.busy ? 'none' : 'auto'} aria-hidden={voice.busy}
            style={{ flex: 1, flexDirection: 'row', gap: 2, alignItems: 'flex-end', opacity: voice.busy ? 0 : 1 }}>
          {voiceUpload ? <View style={layout.icon} /> : <AttachButton record={voice.enabled ? voice.start : undefined} pick={upload.pick} onChoosing={setPicking} onOpen={() => setStickers(false)} />}
          <View
            style={[
              styles.field,
              isIOS && over && { borderWidth: 1, borderColor: colors.danger },
            ]}
          >
            <ComposerField title={canSendWithKeyboard ? strings.send : undefined}
              send={() => { if (canSendWithKeyboard && input.current?.isFocused()) submit() }}>
              {web && <AppText variant="caption" tone="secondary">
                <label htmlFor="message-input" style={{ display: 'block' }}>{label}</label>
              </AppText>}
              {/* After rapid deletes iOS can measure the previous native value. Let
                  the same text layout engine size the current draft at the field's
                  exact width. A trailing newline needs an empty final line. */}
              {Platform.OS === 'ios' && (
                <Text aria-hidden accessible={false} numberOfLines={6}
                  style={[styles.input, inputStyle, { opacity: 0 }]}>
                  {draft.text || label}{draft.text.endsWith('\n') && '\u200b'}
                </Text>
              )}
              <TextInput
                ref={input}
                nativeID={web ? 'message-input' : undefined}
                value={draft.text}
                onChangeText={text => {
                  if (voice.pending()) return
                  mentions.onChangeText(text)
                  if (active && chat && input.current?.isFocused()) typing.input(chat, !!text.trim())
                }}
                onSelectionChange={mentions.onSelectionChange}
                {...(web ? { multiline: true, 'aria-invalid': over, 'aria-describedby': counter ? 'message-limit' : undefined }
                  : multilinePrompt(label, draft.text))}
                placeholderTextColor={colors.placeholder}
                selectionColor={colors.accent}
                numberOfLines={Platform.OS === 'web' ? 1 : undefined}
                onFocus={() => setFocused(true)}
                onBlur={() => {
                  setFocused(false)
                  if (chat) typing.stop(chat)
                }}
                onLayout={() => { resizeWeb(true); measure() }}
                onKeyPress={event => {
                  if (Platform.OS !== 'web') return
                  const key: Partial<WebKey> = event.nativeEvent
                  if (key.key !== 'Enter' || key.shiftKey || key.isComposing || composing.current || key.keyCode === 229) return
                  event.preventDefault()
                  if (active && !key.repeat) submit()
                }}
                style={[
                  styles.input, inputStyle, { color: colors.text },
                  Platform.OS === 'ios' && StyleSheet.absoluteFill,
                ]}
              />
            </ComposerField>
          </View>
          {!voiceUpload && <IconButton ref={stickerButton} icon={Smile} symbol="face.smiling" selected={stickers} label={media.stickers}
            onPress={() => setStickers(value => !value)} />}
          </View>
          {voice.busy && <VoicePanel voice={voice} compact={detailWidth < 430} />}
          {voice.enabled || voice.busy ? <VoiceButton voice={voice} empty={!draft.text.trim()}
            disabled={disabled} submit={submit} /> : <Pressable
            accessibilityRole="button"
            accessibilityLabel={strings.send}
            {...(web && { dataSet: { sc: 'primary' } })}
            accessibilityState={{ disabled }}
            disabled={disabled}
            onPress={submit}
            style={({ pressed }) => [
              layout.icon,
              isIPad && !disabled && { cursor: 'pointer' },
              { backgroundColor: disabled ? colors.disabled : pressed ? colors.text : colors.accent },
            ]}
          >
            <SymbolIcon icon={ArrowUp} symbol="arrow.up" size={22} bold
              color={disabled ? colors.onDisabled : colors.onAccent} />
          </Pressable>}
        </Panel>
        {upload.dragging && <View pointerEvents="none" style={[StyleSheet.absoluteFill, styles.drop,
          { backgroundColor: colors.sent, borderColor: colors.accent }]}>
          <FileUp color={colors.accent} size={22} />
          <AppText accessibilityLiveRegion="polite" variant="callout" tone="accent"
            style={{ flexShrink: 1, fontWeight: '600' }}>{media.drop}</AppText>
        </View>}
      </View>
    </View>
  )
}

// Keep the sheet mounted through dismissal, including when choosing a person
// or sending a sticker removes the inline picker. Only then restore the keyboard.
function ExpandedTray({ title, children, onDismiss }: {
  title: string; children: React.ReactNode; onDismiss: () => void
}) {
  const [visible, setVisible] = useState(true)
  const [hidden, setHidden] = useState(AppState.currentState !== 'active')
  useEffect(() => {
    const subscription = AppState.addEventListener('change', state => setHidden(state !== 'active'))
    return () => subscription.remove()
  }, [])
  const close = () => setVisible(false)
  return <PhoneSheet size="large" visible={visible && !!children} hidden={hidden} close={close} back={close}
    onDismiss={onDismiss} pages={[{ key: 'picker', title, content: children }]} />
}

const styles = StyleSheet.create({
  phoneFooter: { paddingVertical: space.sm, paddingHorizontal: 10 },
  webFooter: { padding: space.md },
  content: { width: '100%', maxWidth: 840, alignSelf: 'center', gap: space.sm },
  horizontal: { flexDirection: 'row', alignItems: 'center' },
  sideTray: { width: '36%' },
  expandable: { flexDirection: 'row', alignItems: 'center' },
  sideCounter: { maxWidth: '20%', paddingRight: 0 },
  row: { flexDirection: 'row', alignItems: 'flex-end', padding: 5, gap: 2 },
  field: { flex: 1, minWidth: 0, borderRadius: radius.round, paddingHorizontal: 2 },
  input: { paddingHorizontal: 0, ...typography.body },
  drop: { ...layout.row, borderRadius: radius.floating, paddingHorizontal: space.lg, borderStyle: 'dashed',
    borderWidth: 2, justifyContent: 'center' },
  tray: { overflow: 'hidden', borderRadius: radius.panel },
  trayContent: { padding: space.md, gap: space.sm },
  withReply: { paddingHorizontal: space.md, paddingVertical: space.xs, gap: space.xs },
  counter: { textAlign: 'right', paddingRight: space.md, fontVariant: ['tabular-nums'] },
})
