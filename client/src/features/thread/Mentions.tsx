import { useQuery } from '@tanstack/react-query'
import { useState, type ComponentRef, type RefObject } from 'react'
import { Platform, Pressable, ScrollView, Text, type TextInput } from 'react-native'
import { chatCommands } from '../../api/groups'
import { changeDraft, insertMention, suggestionAt, type Draft } from '../../sync/mentions'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { strings } from './strings'

export function useMentions(draft: Draft, setDraft: (draft: Draft) => void,
  input: RefObject<ComponentRef<typeof TextInput> | null>, maxHeight = 144) {
  const { colors } = useTheme()
  const { chat, session } = useChats()
  const [cursor, setCursor] = useState(draft.text.length)
  const range = chat?.kind === 'group' && suggestionAt(draft, cursor)
  const { data } = useQuery({
    queryKey: ['groups', session.session_id, chat?.membership_id],
    queryFn: ({ signal }) => chatCommands(session.session_id, chat!).members(signal),
    enabled: !!range, retry: false, gcTime: 0,
  })
  const options = range && data?.items.filter(member => member.username.toLowerCase().startsWith(range.query))
  const suggestions = range && options && options.length > 0 ?
    <ScrollView keyboardShouldPersistTaps="handled" style={{ maxHeight: Math.min(144, maxHeight) }}>
      {options.map(person => <Pressable key={person.account_id} accessibilityRole="button"
        accessibilityLabel={strings.mention(person.username)}
        onPress={() => {
          const next = insertMention(draft, range, person)
          setDraft(next.draft)
          setCursor(next.cursor)
          requestAnimationFrame(() => {
            input.current?.focus()
            if (Platform.OS === 'web') {
              const node = input.current as unknown as HTMLTextAreaElement | null
              node?.setSelectionRange(next.cursor, next.cursor)
            } else input.current?.setSelection(next.cursor, next.cursor)
          })
        }}
        style={({ pressed }) => ({ minHeight: 44, padding: 10, borderRadius: 12,
          backgroundColor: pressed ? colors.sent : colors.surface })}>
        <Text style={{ color: colors.text, fontSize: 16 }}>{person.display_name}
          <Text style={{ color: colors.accent }}> @{person.username}</Text>
        </Text>
      </Pressable>)}
    </ScrollView> : null
  return {
    suggestions,
    dismiss: () => setCursor(0),
    onChangeText(value: string) {
      setCursor(value.length)
      setDraft(changeDraft(draft, value))
    },
    onSelectionChange({ nativeEvent: { selection } }: { nativeEvent: { selection: { start: number; end: number } } }) {
      setCursor(selection.start === selection.end ? selection.end : 0)
    },
  }
}

export function LinkedText({ text, mentions }: Draft) {
  const { colors } = useTheme()
  if (!mentions?.length) return text
  const points = [...text]
  let end = 0
  const nodes = mentions.map(mention => {
    const plain = points.slice(end, mention.start).join('')
    end = mention.end
    return <Text key={mention.start}>{plain}
      <Text style={{ color: colors.accent, fontWeight: '600' }}>{points.slice(mention.start, end).join('')}</Text>
    </Text>
  })
  return <>{nodes}{points.slice(end).join('')}</>
}
