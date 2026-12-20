import { useQuery } from '@tanstack/react-query'
import { Check, Pencil, Trash2 } from 'lucide-react-native'
import { useEffect, useRef, useState, type ComponentRef } from 'react'
import { Pressable, Text, TextInput, View } from 'react-native'
import type { Chat, Message, MessageAction } from '../../api/chat'
import { chatCommands } from '../../api/groups'
import { ApiError } from '../../api/transport'
import type { Draft } from '../../sync/mentions'
import { Action } from '../../ui/controls'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { ErrorText, Label, Note, Option } from '../groups/controls'
import { groupError } from '../groups/strings'
import { media } from '../media/strings'
import { useMentions } from './Mentions'
import { emoji, strings } from './strings'

export function MessageMenu({ chat, messageId }: { chat: Chat; messageId: string }) {
  const { thread, show } = useChats()
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const row = thread.messages.find(message => message.message_id === messageId)
  if (!row || row.deleted_at) return <Note>{row ? strings.deleted : strings.unavailable}</Note>
  return <Actions chat={chat} row={row} close={() => { if (mounted.current) show(null) }} />
}

function Actions({ chat, row, close }: { chat: Chat; row: Message; close: () => void }) {
  const { colors } = useTheme()
  const { session, thread } = useChats()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [version, setVersion] = useState<number>()
  const [conflict, setConflict] = useState(false)
  const [draft, setDraft] = useState<Draft>({ text: '' })
  const input = useRef<ComponentRef<typeof TextInput>>(null)
  const suggestions = useMentions(draft, setDraft, input)
  const mine = session.profile.account_id === row.sender_id
  // The role may have changed without updating this message's own version.
  const { data } = useQuery({
    queryKey: ['groups', session.session_id, chat.membership_id],
    queryFn: ({ signal }) => chatCommands(session.session_id, chat).members(signal),
    enabled: !mine && chat.kind === 'group' && chat.role !== 'member', retry: false, gcTime: 0,
  })
  const author = data?.items.find(member => member.account_id === row.sender_id)
  const moderate = chat.role === 'owner' || (chat.role === 'admin' &&
    (data ? !author || author.role === 'member' : row.can_delete))
  const canDelete = mine || (chat.kind === 'group' && moderate)
  const canEdit = mine && !chat.blocked && row.kind !== 'sticker'
  const caption = row.kind !== 'text'

  async function submit(action: MessageAction) {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      await thread.onChangeMessage(row.message_id, action)
      close()
    } catch (reason) {
      if (reason instanceof ApiError && reason.code === 'version_conflict' && reason.current) {
        setVersion(reason.current.content_version)
        setConflict(true)
      } else if (reason instanceof ApiError && reason.code === 'message_deleted') {
        setError(strings.deleted)
      } else {
        setError(reason instanceof ApiError && reason.code === 'invalid_mentions' ? strings.invalidMentions : groupError(reason))
      }
    } finally {
      setBusy(false)
    }
  }

  if (version !== undefined) {
    const length = [...draft.text].length
    const limit = caption ? 1024 : 4096
    const label = caption ? media.caption : strings.editor
    return <View style={{ gap: 12 }}>
      {conflict && <>
        <ErrorText text={strings.conflict} />
        <Label>{strings.current}</Label>
        <Text selectable style={{ color: colors.text, fontSize: 16, lineHeight: 22 }}>{row.text}</Text>
      </>}
      <Label>{conflict ? strings.draft : label}</Label>
      <TextInput autoFocus ref={input} accessibilityLabel={label} multiline editable={!busy}
        value={draft.text} onChangeText={suggestions.onChangeText} onSelectionChange={suggestions.onSelectionChange}
        style={{ fontSize: 16, lineHeight: 22, textAlignVertical: 'top', color: colors.text, padding: 12,
          minHeight: 96, maxHeight: 200, borderRadius: 12, borderWidth: 1, borderColor: colors.outline }} />
      {!caption && suggestions.suggestions}
      {length > limit && <ErrorText text={strings.overLimit(length - limit)} />}
      {!!error && <ErrorText text={error} />}
      <Action label={conflict ? strings.replace : strings.save} busy={busy}
        disabled={!canEdit || length > limit || (!caption && !draft.text.trim())}
        onPress={() => submit(caption ? { kind: 'caption', text: draft.text, version } : { kind: 'edit', draft, version })} />
    </View>
  }
  return <View style={{ gap: 12 }}>
    <Text numberOfLines={3} style={{ color: colors.secondary, fontSize: 16, lineHeight: 22 }}>
      {row.text || row.attachment?.name || media.sticker}
    </Text>
    {!!error && <ErrorText text={error} />}
    <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 8 }}>
      {Object.entries(emoji).map(([id, symbol]) => {
        const selected = row.reactions?.some(value => value.emoji_id === id && value.mine) ?? false
        if (chat.blocked && !selected) return null
        return <Pressable key={id} accessibilityRole="button" disabled={busy}
          accessibilityState={{ selected }} accessibilityLabel={strings.reaction(symbol, selected)}
          onPress={() => submit({ kind: 'reaction', emoji: id, add: !selected })}
          style={({ pressed }) => ({ minWidth: 48, minHeight: 48, alignItems: 'center', justifyContent: 'center',
            borderRadius: 16, backgroundColor: selected || pressed ? colors.sent : colors.reaction })}>
          <Text style={{ fontSize: 24 }}>{symbol}</Text>
          {selected && <Check size={12} color={colors.accent} style={{ position: 'absolute', right: 2, bottom: 2 }} />}
        </Pressable>
      })}
    </View>
    {canEdit && <Option label={strings.edit} icon={Pencil} disabled={busy} onPress={() => {
      setVersion(row.content_version)
      setDraft({ text: row.text, mentions: row.mentions })
      setError('')
    }} />}
    {canDelete && <Option label={strings.deleteForAll} icon={Trash2} danger disabled={busy}
      confirmation={strings.confirm} confirmLabel={strings.remove} onPress={() => submit({ kind: 'delete' })} />}
  </View>
}
