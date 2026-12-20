import { ArrowUp, Paperclip, Sticker } from 'lucide-react-native'
import { useLayoutEffect, useRef, useState, type ComponentRef } from 'react'
import { Platform, Pressable, StyleSheet, Text, TextInput, View, useWindowDimensions } from 'react-native'
import { useTheme } from '../../ui/theme'
import { IconButton } from '../../ui/controls'
import type { Media } from '../../sync/media'
import type { Draft } from '../../sync/mentions'
import { useChats } from '../chatContext'
import { StickerPicker, UploadCard } from '../media/Picker'
import { media } from '../media/strings'
import { useUpload } from '../media/useUpload'
import { useMentions } from './Mentions'
import { strings } from './strings'

const LINE_HEIGHT = 22
type WebKey = Pick<KeyboardEvent, 'key' | 'isComposing' | 'shiftKey' | 'keyCode' | 'repeat'>

export type ComposerProps = {
  draft: Draft
  onDraft: (value: Draft) => void
  onSend: (media?: Media) => boolean
}

export function Composer({ draft, onDraft, onSend }: ComposerProps) {
  const { colors } = useTheme()
  const { fontScale } = useWindowDimensions()
  const input = useRef<ComponentRef<typeof TextInput>>(null)
  const [height, setHeight] = useState(44)
  const [focused, setFocused] = useState(false)
  const [stickers, setStickers] = useState(false)
  const { chat } = useChats()
  const upload = useUpload(chat)
  const { attempt } = upload
  const limit = attempt ? 1024 : 4096
  const label = attempt ? media.caption : strings.composer
  const mentions = useMentions(draft, onDraft, input)
  const length = Array.from(draft.text).length
  const over = length > limit
  const disabled = over || !!upload.replacement || (attempt ? !attempt.ready : !draft.text.trim())
  const maxHeight = 6 * LINE_HEIGHT * fontScale + 22

  // scrollHeight includes the current box height. Reset it before measuring deletions.
  function resizeWeb() {
    if (Platform.OS !== 'web' || !input.current) return
    const node = input.current as unknown as HTMLTextAreaElement
    node.style.height = 'auto'
    node.style.height = Math.min(maxHeight, Math.max(44, node.scrollHeight)) + 'px'
  }

  useLayoutEffect(resizeWeb, [draft.text, maxHeight])

  function submit() {
    if (disabled) return
    if (attempt) {
      if (!attempt.ready || !attempt.ticket || attempt.kind === 'avatar') return
      if (onSend({ kind: attempt.kind, asset_id: attempt.ticket.asset_id, name: attempt.file.name })) upload.clear(true)
    } else onSend()
    input.current?.focus()
  }

  return (
    <View style={[styles.footer, { backgroundColor: colors.surface, borderColor: colors.divider }]}>
      <View style={styles.content}>
        {stickers ? <StickerPicker send={value => {
          if (onSend(value)) setStickers(false)
        }} /> : <UploadCard upload={upload} />}
        {!attempt && !stickers && mentions.suggestions}
        {length >= limit * 0.9 && (
          <Text
            accessibilityLiveRegion="polite"
            style={[styles.counter, { color: over ? colors.danger : colors.secondary }]}
          >
            {over ? strings.overLimit(length - limit) : `${length} / ${limit}`}
          </Text>
        )}
        <View style={styles.row}>
          <IconButton icon={Paperclip} label={media.attach} onPress={() => {
            setStickers(false)
            void upload.pick()
          }} />
          <View
            style={[
              styles.field,
              { borderColor: over ? colors.danger : colors.outline },
              focused && { outlineStyle: 'solid', outlineColor: colors.focus, outlineOffset: 2, outlineWidth: 2 },
            ]}
          >
            <TextInput
              ref={input}
              value={draft.text}
              onChangeText={mentions.onChangeText}
              onSelectionChange={mentions.onSelectionChange}
              placeholder={label}
              accessibilityLabel={label}
              placeholderTextColor={colors.secondary}
              selectionColor={colors.accent}
              multiline
              numberOfLines={Platform.OS === 'web' ? 1 : undefined}
              onFocus={() => setFocused(true)}
              onBlur={() => setFocused(false)}
              onLayout={resizeWeb}
              onContentSizeChange={Platform.OS === 'web' ? undefined : event => {
                setHeight(event.nativeEvent.contentSize.height)
              }}
              onKeyPress={event => {
                if (Platform.OS !== 'web') return
                const key: Partial<WebKey> = event.nativeEvent
                if (key.key !== 'Enter' || key.shiftKey || key.isComposing || key.keyCode === 229) return
                event.preventDefault()
                if (!key.repeat) submit()
              }}
              style={[
                styles.input, { color: colors.text, maxHeight },
                Platform.OS === 'web' ? { outlineWidth: 0 } : { height: draft.text ? height : 44 },
              ]}
            />
          </View>
          <IconButton icon={Sticker} label={media.stickers} onPress={() => setStickers(value => !value)} />
          <Pressable
            accessibilityRole="button"
            accessibilityLabel={strings.send}
            accessibilityState={{ disabled }}
            disabled={disabled}
            onPress={submit}
            style={({ pressed }) => [
              styles.send,
              { backgroundColor: disabled ? colors.reaction : colors.accent, opacity: pressed ? 0.78 : 1 },
            ]}
          >
            <ArrowUp size={24} strokeWidth={2.5} color={disabled ? colors.secondary : colors.onAccent} />
          </Pressable>
        </View>
      </View>
    </View>
  )
}

const styles = StyleSheet.create({
  footer: { paddingVertical: 12, paddingHorizontal: 16, borderTopWidth: StyleSheet.hairlineWidth },
  content: { width: '100%', maxWidth: 840, alignSelf: 'center', gap: 8 },
  row: { flexDirection: 'row', alignItems: 'flex-end', gap: 4 },
  field: { flex: 1, minWidth: 0, borderWidth: 1, borderRadius: 22, paddingHorizontal: 16 },
  input: { paddingHorizontal: 0, paddingVertical: 11, minHeight: 44, fontSize: 16, lineHeight: LINE_HEIGHT },
  send: { width: 44, height: 44, marginBottom: 1, borderRadius: 22, alignItems: 'center', justifyContent: 'center' },
  counter: { fontSize: 13, lineHeight: 18, textAlign: 'right', paddingRight: 56 },
})
