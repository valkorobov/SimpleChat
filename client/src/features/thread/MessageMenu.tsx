import { useQuery } from '@tanstack/react-query'
import { Check, Pencil, Trash2 } from 'lucide-react-native'
import { useEffect, useRef, useState, type ComponentRef } from 'react'
import { Pressable, View, type TextInput } from 'react-native'
import type { Chat, Message, MessageAction } from '../../api/chat'
import { chatCommands } from '../../api/groups'
import { ApiError } from '../../api/transport'
import type { Draft } from '../../sync/mentions'
import { Action, AppText, Field, Notice } from '../../ui/controls'
import { layout, space } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { Label, Note, Option } from '../groups/controls'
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
    return <View style={{ gap: space.md }}>
      {conflict && <>
        <Notice text={strings.conflict} />
        <Label>{strings.current}</Label>
        <AppText selectable>{row.text}</AppText>
      </>}
      <Label>{conflict ? strings.draft : label}</Label>
      <Field autoFocus ref={input} accessibilityLabel={label} multiline editable={!busy} invalid={length > limit}
        value={draft.text} onChangeText={suggestions.onChangeText} onSelectionChange={suggestions.onSelectionChange}
        style={{ maxHeight: 200 }} />
      {!caption && suggestions.suggestions}
      {length > limit && <Notice text={strings.overLimit(length - limit)} />}
      {!!error && <Notice text={error} />}
      <Action label={conflict ? strings.replace : strings.save} busy={busy}
        disabled={!canEdit || length > limit || (!caption && !draft.text.trim())}
        onPress={() => submit(caption ? { kind: 'caption', text: draft.text, version } : { kind: 'edit', draft, version })} />
    </View>
  }
  return <View style={{ gap: space.md }}>
    <AppText numberOfLines={3} tone="secondary">
      {row.text || row.attachment?.name || media.sticker}
    </AppText>
    {!!error && <Notice text={error} />}
    <View style={[layout.row, { flexWrap: 'wrap', gap: space.sm }]}>
      {Object.entries(emoji).map(([id, symbol]) => {
        const selected = row.reactions?.some(value => value.emoji_id === id && value.mine) ?? false
        if (chat.blocked && !selected) return null
        return <Pressable key={id} accessibilityRole="button" disabled={busy}
          accessibilityState={{ selected, disabled: busy }} accessibilityLabel={strings.reaction(symbol, selected)}
          onPress={() => submit({ kind: 'reaction', emoji: id, add: !selected })}
          style={({ pressed }) => ({ minWidth: 48, minHeight: 48, alignItems: 'center', justifyContent: 'center',
            borderRadius: 16, backgroundColor: pressed ? colors.pressed : selected ? colors.selected : colors.reaction })}>
          <AppText style={{ fontSize: 24, lineHeight: 30 }}>{symbol}</AppText>
          {selected && <View style={{ position: 'absolute', right: 2, bottom: 2 }}>
            <SymbolIcon icon={Check} symbol="checkmark" size={12} color={colors.accent} bold />
          </View>}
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
