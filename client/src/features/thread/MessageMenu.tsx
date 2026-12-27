import { Bookmark, Check, Copy, Forward, Pencil, Reply, Trash2 } from 'lucide-react-native'
import { useEffect, useRef, useState, type ComponentRef } from 'react'
import { Platform, Pressable, ScrollView, View, type TextInput } from 'react-native'
import type { Chat, Message, MessageAction } from '../../api/chat'
import { ApiError } from '../../api/transport'
import type { Draft } from '../../sync/mentions'
import { Action, AppText, Field, Notice, Separator } from '../../ui/controls'
import { getCopyText } from '../../ui/interactions'
import { layout, space } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { useSheetForm } from '../../ui/Sheet'
import { useTheme } from '../../ui/theme'
import { useChats, type MessageMode } from '../chatContext'
import { ForwardPicker } from '../forwarding/ForwardPicker'
import { Confirmation, Label, LoadState, Note, Option } from '../groups/controls'
import { canModerate, canReplyTo, messageRights } from '../groups/permissions'
import { groupError, groups } from '../groups/strings'
import { useMembers } from '../groups/useMembers'
import { media } from '../media/strings'
import { useMentions } from './Mentions'
import { emoji, strings } from './strings'

export function MessageMenu({ chat, messageId, mode }: { chat: Chat; messageId: string; mode?: MessageMode }) {
  const { thread, show } = useChats()
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const row = thread.getContextMessage(messageId) ?? thread.messages.find(message => message.message_id === messageId)
  useEffect(() => { if (!row || row.deleted_at) show(null) }, [row, show])
  if (!row || row.deleted_at) return null
  if (mode === 'forward') return <ForwardPicker source={chat} row={row} />
  return <Actions chat={chat} row={row} mode={mode} close={() => { if (mounted.current) show(null) }} />
}

function Actions({ chat, row, close, mode }: { chat: Chat; row: Message; close: () => void; mode?: MessageMode }) {
  const { colors } = useTheme()
  const { session, thread, show, online, savedEnabled, saveMessage, forwardingEnabled, leaveVoice } = useChats()
  const web = Platform.OS === 'web'
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [version, setVersion] = useState(mode === 'edit' ? row.content_version : undefined)
  const [deleting, setDeleting] = useState(mode === 'delete')
  const [conflict, setConflict] = useState(false)
  const [draft, setDraft] = useState<Draft>({ text: row.text, mentions: row.mentions })
  const input = useRef<ComponentRef<typeof TextInput>>(null)
  const suggestions = useMentions(draft, setDraft, input)
  const mine = session.profile.account_id === row.sender_id
  const checkAuthor = !mine && chat.kind === 'group' && chat.role === 'admin'
  const roster = useMembers(chat, checkAuthor)
  const moderate = canModerate(chat, row.sender_id, roster.role === 'admin' ? roster.data?.items : undefined)
  const { edit: canEdit, remove: canDelete, copy: canCopy } = messageRights(row, mine, chat.blocked, moderate)
  const caption = row.kind !== 'text'
  const canForward = forwardingEnabled && online && !chat.blocked && !leaveVoice.current
  const saved = chat.kind === 'saved'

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

  const length = [...draft.text].length
  const limit = caption ? 1024 : 4096
  const save = conflict ? strings.replace : strings.save
  const disabled = !canEdit || length > limit || (!caption && !draft.text.trim())
  function saveEdit() {
    if (version === undefined || disabled) return
    void submit(caption ? { kind: 'caption', text: draft.text, version } : { kind: 'edit', draft, version })
  }
  const sheet = useSheetForm(version !== undefined && canEdit ? {
    // On a conflict require the explicitly labelled replacement action in the form.
    label: conflict ? undefined : save, dirty: draft.text !== row.text, submit: saveEdit, disabled: disabled || busy,
  } : undefined)
  if (deleting) {
    if (checkAuthor && !roster.data) return <LoadState loading="Загружаем участников группы" pending={roster.pending} retry={roster.retry} />
    if (!canDelete) return <Note>{groups.noRights}</Note>
    return <View style={{ gap: space.md }}>
      <Label>{saved ? 'Удалить сообщение из Избранного?' : strings.confirm}</Label>
      <AppText numberOfLines={3}>{row.text || row.attachment?.name || media.sticker}</AppText>
      {!!error && <Notice text={error} />}
      <Confirmation label={saved ? strings.deleteSaved : strings.remove}
        detail={saved ? strings.savedHint : strings.deleteHint} danger disabled={busy}
        cancel={mode ? close : () => setDeleting(false)} onPress={() => submit({ kind: 'delete' })} />
    </View>
  }
  if (version !== undefined) {
    if (!canEdit) return <Note>{groups.noRights}</Note>
    const label = caption ? media.caption : strings.editor
    return <View style={{ gap: space.md }}>
      {conflict && <>
        <Notice text={strings.conflict} />
        <Label>{strings.current}</Label>
        <AppText selectable>{row.text}</AppText>
      </>}
      {conflict ? <Label>{strings.draft}</Label> : !web && <Label>{label}</Label>}
      <Field autoFocus ref={input} label={web ? label : undefined}
        accessibilityLabel={label} multiline editable={!busy} invalid={length > limit}
        aria-describedby={length > limit ? 'edit-limit' : undefined}
        value={draft.text} onChangeText={suggestions.onChangeText} onSelectionChange={suggestions.onSelectionChange}
        style={{ maxHeight: 200 }} />
      {!caption && suggestions.suggestions &&
        <ScrollView keyboardShouldPersistTaps="handled" style={{ maxHeight: 144 }}>{suggestions.suggestions}</ScrollView>}
      {length > limit && <Notice nativeID="edit-limit" text={strings.overLimit(length - limit)} />}
      {!!error && <Notice text={error} />}
      {(!sheet || conflict) && <Action label={save} busy={busy} disabled={disabled} onPress={saveEdit} />}
    </View>
  }
  const copyText = canCopy ? getCopyText() : undefined
  return <View style={{ gap: web ? space.xs : space.md }}>
    <AppText numberOfLines={web ? 1 : 3} tone="secondary"
      style={web && { paddingHorizontal: space.sm, paddingBottom: space.sm }}>
      {row.text || row.attachment?.name || media.sticker}
    </AppText>
    {!!error && <Notice text={error} />}
    <View {...(web && { dataSet: { sc: 'reactions' } })}
      style={[layout.row, { flexWrap: 'wrap', gap: web ? space.xs : space.sm }]}>
      {Object.entries(emoji).map(([id, symbol]) => {
        const selected = row.reactions?.some(value => value.emoji_id === id && value.mine) ?? false
        if (chat.blocked && !selected) return null
        return <Pressable key={id} accessibilityRole="button" disabled={busy}
          accessibilityState={{ selected, disabled: busy }} accessibilityLabel={strings.reaction(symbol, selected)}
          onPress={() => submit({ kind: 'reaction', emoji: id, add: !selected })}
          aria-pressed={web ? selected : undefined}
          style={({ pressed }) => ({ minWidth: web ? 44 : 48, minHeight: web ? 44 : 48, alignItems: 'center', justifyContent: 'center',
            borderRadius: 16, backgroundColor: pressed ? colors.canvas : selected ? colors.selected : colors.reaction })}>
          <AppText style={{ fontSize: 24, lineHeight: 30 }}>{symbol}</AppText>
          {selected && <View style={{ position: 'absolute', right: 2, bottom: 2 }}>
            <SymbolIcon icon={Check} symbol="checkmark" size={12} color={colors.accent} bold />
          </View>}
        </Pressable>
      })}
    </View>
    {web && <Separator />}
    {canReplyTo(row, chat.blocked, thread.canReply) &&
      <Option label={strings.reply} icon={Reply} symbol="arrowshape.turn.up.left" disabled={busy}
        onPress={() => { thread.onReply(row.message_id); close() }} />}
    {savedEnabled && !saved && canForward &&
      <Option label={strings.saveToSaved} icon={Bookmark} symbol="bookmark" disabled={busy}
        onPress={() => { if (!leaveVoice.current) { close(); void saveMessage(chat, row) } }} />}
    {canForward &&
      <Option label="Переслать" icon={Forward} symbol="arrowshape.turn.up.right" disabled={busy}
        onPress={() => { if (!leaveVoice.current) show({ messageId: row.message_id, mode: 'forward' }) }} />}
    {copyText && <Option label={strings.copy} icon={Copy} symbol="doc.on.doc" disabled={busy}
      onPress={() => { void copyText(row.text).then(close, () => setError(web ? strings.copyFailed : strings.nativeCopyFailed)) }} />}
    {canEdit && <Option label={strings.edit} icon={Pencil} symbol="pencil" disabled={busy} onPress={() => {
      if (web) return show({ messageId: row.message_id, mode: 'edit' })
      setVersion(row.content_version)
      setDraft({ text: row.text, mentions: row.mentions })
      setError('')
    }} />}
    {canDelete && <Option label={saved ? strings.deleteSaved : strings.deleteForAll} icon={Trash2} symbol="trash" danger disabled={busy}
      onPress={() => {
        if (web) return show({ messageId: row.message_id, mode: 'delete' })
        setError('')
        setDeleting(true)
      }} />}
  </View>
}
