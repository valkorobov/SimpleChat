import { ArrowUp } from 'lucide-react-native'
import { useLayoutEffect, useRef, useState, type ComponentRef } from 'react'
import { Platform, Pressable, StyleSheet, Text, TextInput, View, useWindowDimensions } from 'react-native'
import { useTheme } from '../../ui/theme'
import type { Draft } from '../../sync/mentions'
import { useMentions } from './Mentions'
import { strings } from './strings'

const LIMIT = 4096
const LINE_HEIGHT = 22
type WebKey = Pick<KeyboardEvent, 'key' | 'isComposing' | 'shiftKey' | 'keyCode' | 'repeat'>

export type ComposerProps = {
  draft: Draft
  onDraft: (value: Draft) => void
  onSend: () => void
}

export function Composer({ draft, onDraft, onSend }: ComposerProps) {
  const { colors } = useTheme()
  const { fontScale } = useWindowDimensions()
  const input = useRef<ComponentRef<typeof TextInput>>(null)
  const [height, setHeight] = useState(44)
  const [focused, setFocused] = useState(false)
  const mentions = useMentions(draft, onDraft, input)
  const length = Array.from(draft.text).length
  const over = length > LIMIT
  const disabled = !draft.text.trim() || over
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
    onSend()
    input.current?.focus()
  }

  return (
    <View style={[styles.footer, { backgroundColor: colors.surface, borderColor: colors.divider }]}>
      <View style={styles.content}>
        {mentions.suggestions}
        {length >= LIMIT * 0.9 && (
          <Text
            accessibilityLiveRegion="polite"
            style={[styles.counter, { color: over ? colors.danger : colors.secondary }]}
          >
            {over ? strings.overLimit(length - LIMIT) : `${length} / ${LIMIT}`}
          </Text>
        )}
        <View style={styles.row}>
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
              placeholder={strings.composer}
              accessibilityLabel={strings.composer}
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
  row: { flexDirection: 'row', alignItems: 'flex-end', gap: 12 },
  field: { flex: 1, minWidth: 0, borderWidth: 1, borderRadius: 22, paddingHorizontal: 16 },
  input: { paddingHorizontal: 0, paddingVertical: 11, minHeight: 44, fontSize: 16, lineHeight: LINE_HEIGHT },
  send: { width: 44, height: 44, marginBottom: 1, borderRadius: 22, alignItems: 'center', justifyContent: 'center' },
  counter: { fontSize: 13, lineHeight: 18, textAlign: 'right', paddingRight: 56 },
})
