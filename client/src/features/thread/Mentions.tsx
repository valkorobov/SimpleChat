import { useQuery } from '@tanstack/react-query'
import { useState, type ComponentRef, type RefObject } from 'react'
import { Platform, Pressable, Text, View, type TextInput } from 'react-native'
import { chatCommands } from '../../api/groups'
import { changeDraft, insertMention, suggestionAt, type Draft } from '../../sync/mentions'
import { AppText, ListRow, Notice } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { strings } from './strings'

export function useMentions(draft: Draft, setDraft: (draft: Draft) => void,
  input: RefObject<ComponentRef<typeof TextInput> | null>) {
  const { colors } = useTheme()
  const { chat, session } = useChats()
  const [cursor, setCursor] = useState(draft.text.length)
  const range = chat?.kind === 'group' && suggestionAt(draft, cursor)
  const { data, isPending, isError, refetch } = useQuery({
    queryKey: ['groups', session.session_id, chat?.membership_id],
    queryFn: ({ signal }) => chatCommands(session.session_id, chat!).members(signal),
    enabled: !!range, networkMode: 'always', retry: false, gcTime: 0,
  })
  const options = range && !isError ? data?.items.filter(member => member.username.toLowerCase().startsWith(range.query)) : undefined
  const suggestions = range && options?.length ?
    options.map(person => <Pressable key={person.account_id} accessibilityRole="button"
      {...(Platform.OS === 'web' && { dataSet: { sc: 'mention' } })}
      accessibilityLabel={strings.mention(person.username)}
      accessibilityValue={Platform.OS === 'ios' ? { text: person.display_name } : undefined}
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
      <Text style={{ color: colors.text, fontSize: 16 }}>
        {Platform.OS === 'ios'
          ? <><Text style={{ color: colors.accent }}>@{person.username}</Text> {person.display_name}</>
          : <>{person.display_name} <Text style={{ color: colors.accent }}>@{person.username}</Text></>}
      </Text>
    </Pressable>) : range ? <View style={{ padding: space.sm }}>
      {isError ? <>
        <Notice text={strings.mentionsFailed} />
        <ListRow action label={strings.retry} onPress={() => {
          input.current?.focus()
          void refetch()
        }} />
      </> : <AppText accessibilityLiveRegion="polite" variant="callout" tone="secondary">
        {isPending ? strings.loadingMembers : strings.noMembers}
      </AppText>}
    </View> : null
  return {
    suggestions,
    hasMatches: !!options?.length,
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
