import { ArrowUp, Sticker } from 'lucide-react-native'
import { useLayoutEffect, useRef, useState, useSyncExternalStore, type ComponentRef } from 'react'
import { Platform, Pressable, ScrollView, StyleSheet, Text, TextInput, View, useWindowDimensions, type ViewInstance } from 'react-native'
import { AppText, IconButton } from '../../ui/controls'
import { layout, radius, space, target, typography } from '../../ui/metrics'
import { Panel, SymbolIcon } from '../../ui/platform'
import { ComposerField } from '../../ui/tablet'
import { useTheme } from '../../ui/theme'
import { isIOS, isIPad } from '../../platform/apple'
import type { Media } from '../../sync/media'
import type { Draft } from '../../sync/mentions'
import { useChats } from '../chatContext'
import { AttachButton } from '../media/AttachButton'
import { StickerPicker, UploadCard } from '../media/Picker'
import { media } from '../media/strings'
import { useUpload } from '../media/useUpload'
import { useMentions } from './Mentions'
import { inputLimits } from './geometry'
import { strings } from './strings'

const LINE_HEIGHT = typography.body.lineHeight
type WebKey = Pick<KeyboardEvent, 'key' | 'isComposing' | 'shiftKey' | 'keyCode' | 'repeat'>

export type ComposerProps = {
  getDraft: () => Draft
  subscribeDraft: (notify: () => void) => () => void
  onDraft: (value: Draft) => void
  onSend: (media?: Media) => boolean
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
  const [sizes, setSizes] = useState({ outside: 0, tray: 0 })
  const [picking, setPicking] = useState(false)
  const [focused, setFocused] = useState(false)
  const [stickers, setStickers] = useState(false)
  const { chat } = useChats()
  const upload = useUpload(chat)
  const { attempt } = upload
  const limit = attempt ? 1024 : 4096
  const label = attempt ? media.caption : strings.composer
  const length = Array.from(draft.text).length
  const over = length > limit
  const disabled = over || !!upload.replacement || (attempt ? attempt.phase !== 'ready' : !draft.text.trim())
  const counter = length >= limit * .9
  const spaceForInput = (available || screenHeight) - sizes.outside
  const { minHeight, maxTray, maxHeight } = inputLimits(spaceForInput, LINE_HEIGHT * fontScale, sizes.tray)
  const mentions = useMentions(draft, onDraft, input, maxTray)
  const suggestions = !attempt && !stickers && !upload.error && mentions.suggestions
  const hasTray = !!(stickers || attempt || upload.error || upload.replacement || suggestions)
  const choosing = !!(picking || stickers || suggestions || upload.replacement)
  const canSendWithKeyboard = active && !choosing && !disabled
  useLayoutEffect(() => { onChoosing(choosing) }, [choosing, onChoosing])

  function measure() {
    if (!input.current || !footer.current) return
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
  function resizeWeb() {
    if (Platform.OS !== 'web' || !input.current) return
    const node = input.current as unknown as HTMLTextAreaElement
    node.style.height = 'auto'
    node.style.height = Math.min(maxHeight, Math.max(minHeight, node.scrollHeight)) + 'px'
  }

  useLayoutEffect(resizeWeb, [draft.text, minHeight, maxHeight])

  function submit() {
    if (disabled) return
    if (attempt) {
      if (attempt.phase !== 'ready' || !attempt.ticket || attempt.kind === 'avatar') return
      if (onSend({ kind: attempt.kind, asset_id: attempt.ticket.asset_id, name: attempt.file.name })) upload.clear(true)
    } else onSend()
    input.current?.focus()
  }

  return (
    <View ref={footer} collapsable={false} onLayout={measure} style={isIOS ? styles.phoneFooter :
      [styles.footer, { backgroundColor: colors.surface, borderColor: colors.divider }]}>
      <View style={styles.content}>
        {hasTray && <View ref={tray} collapsable={false} onLayout={measure}
          style={[styles.tray, { maxHeight: maxTray, backgroundColor: colors.surface }]}>
          {suggestions || <ScrollView keyboardShouldPersistTaps="handled" style={{ maxHeight: maxTray }}
            contentContainerStyle={styles.trayContent}>
            <UploadCard upload={upload} />
            {stickers && <StickerPicker send={value => {
              if (onSend(value)) setStickers(false)
            }} />}
          </ScrollView>}
        </View>}
        {counter && (
          <AppText accessibilityLiveRegion="polite" variant="caption" tone={over ? 'danger' : 'secondary'}
            style={styles.counter}>
            {over ? strings.overLimit(length - limit) : `${length} / ${limit}`}
          </AppText>
        )}
        <Panel floating={isIOS} style={[styles.row, isIOS && styles.phoneRow]}>
          <AttachButton pick={upload.pick} onChoosing={setPicking} onOpen={() => setStickers(false)} />
          <View
            style={[
              styles.field,
              { borderColor: over ? colors.danger : colors.outline },
              isIOS && styles.phoneField,
              focused && !isIOS && layout.focus,
              focused && !isIOS && { outlineColor: colors.focus },
              isIOS && over && { borderWidth: 1 },
            ]}
          >
            <ComposerField title={canSendWithKeyboard ? strings.send : undefined}
              send={() => { if (canSendWithKeyboard && input.current?.isFocused()) submit() }}>
              {/* After rapid deletes iOS can measure the previous native value. Let
                  the same text layout engine size the current draft at the field's
                  exact width. A trailing newline needs an empty final line. */}
              {Platform.OS === 'ios' && (
                <Text aria-hidden accessible={false} numberOfLines={6}
                  style={[styles.input, { minHeight, maxHeight, opacity: 0 }]}>
                  {draft.text || label}{draft.text.endsWith('\n') && '\u200b'}
                </Text>
              )}
              <TextInput
                ref={input}
                value={draft.text}
                onChangeText={mentions.onChangeText}
                onSelectionChange={mentions.onSelectionChange}
                placeholder={label}
                accessibilityLabel={label}
                placeholderTextColor={colors.placeholder}
                selectionColor={colors.accent}
                multiline
                numberOfLines={Platform.OS === 'web' ? 1 : undefined}
                onFocus={() => setFocused(true)}
                onBlur={() => setFocused(false)}
                onLayout={() => { resizeWeb(); measure() }}
                onKeyPress={event => {
                  if (Platform.OS !== 'web') return
                  const key: Partial<WebKey> = event.nativeEvent
                  if (key.key !== 'Enter' || key.shiftKey || key.isComposing || key.keyCode === 229) return
                  event.preventDefault()
                  if (!key.repeat) submit()
                }}
                style={[
                  styles.input, { color: colors.text, minHeight, maxHeight },
                  Platform.OS === 'ios' && StyleSheet.absoluteFill,
                  Platform.OS === 'web' && { outlineWidth: 0 },
                ]}
              />
            </ComposerField>
          </View>
          <IconButton icon={Sticker} symbol="face.smiling" selected={stickers} label={media.stickers}
            onPress={() => setStickers(value => !value)} />
          <Pressable
            accessibilityRole="button"
            accessibilityLabel={strings.send}
            accessibilityState={{ disabled }}
            disabled={disabled}
            onPress={submit}
            style={({ pressed }) => [
              styles.send, isIOS && { marginBottom: 0 },
              isIPad && !disabled && { cursor: 'pointer' },
              { backgroundColor: disabled ? colors.disabled : colors.accent, opacity: pressed ? 0.78 : 1 },
            ]}
          >
            <SymbolIcon icon={ArrowUp} symbol="arrow.up" size={22} bold
              color={disabled ? colors.onDisabled : colors.onAccent} />
          </Pressable>
        </Panel>
      </View>
    </View>
  )
}

const styles = StyleSheet.create({
  phoneFooter: { paddingVertical: space.sm, paddingHorizontal: 10 },
  phoneRow: { padding: 5, gap: 2 },
  phoneField: { paddingHorizontal: 2, borderWidth: 0 },
  footer: { paddingVertical: space.md, paddingHorizontal: space.lg, borderTopWidth: StyleSheet.hairlineWidth },
  content: { width: '100%', maxWidth: 840, alignSelf: 'center', gap: space.sm },
  row: { flexDirection: 'row', alignItems: 'flex-end', gap: space.xs },
  field: { flex: 1, minWidth: 0, borderWidth: 1, borderRadius: radius.round, paddingHorizontal: space.lg },
  input: { paddingHorizontal: 0, paddingVertical: 11, minHeight: target, ...typography.body },
  send: { ...layout.icon, marginBottom: 1 },
  tray: { overflow: 'hidden', borderRadius: radius.panel },
  trayContent: { padding: space.md, gap: space.sm },
  counter: { textAlign: 'right', paddingRight: space.md, fontVariant: ['tabular-nums'] },
})
