import { useQuery } from '@tanstack/react-query'
import { Ban, Check, UserRoundCheck, X } from 'lucide-react-native'
import { useState } from 'react'
import { TextInput, View } from 'react-native'
import type { Chat } from '../../api/chat'
import { blockedPeople, chatCommands, declineInvite, setBlocked } from '../../api/groups'
import { Avatar } from '../../ui/Avatar'
import { Action } from '../../ui/controls'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { Label, LoadState, Note, Option, Person, useGroupTask } from './controls'
import { groups } from './strings'

type Select = { select: (chat: Chat) => void }

export function GroupEditor({ chat, select }: Select & { chat?: Chat }) {
  const { colors } = useTheme()
  const { session, show, createGroup } = useChats()
  const [title, setTitle] = useState(chat?.title ?? '')
  const [description, setDescription] = useState(chat?.description ?? '')
  const { busy, run, feedback } = useGroupTask()
  const style = { minHeight: 48, padding: 12, fontSize: 16, color: colors.text,
    borderRadius: 12, borderWidth: 1, borderColor: colors.outline }
  function submit() {
    const fields = { title: title.trim(), description: description.trim() || null }
    if (chat) void run(() => chatCommands(session.session_id, chat).edit(fields), () => show('chatInfo'))
    else void run(() => createGroup(fields.title, fields.description), select)
  }
  return <View style={{ gap: 12 }}>
    {!chat && <Note>{groups.about}</Note>}
    <TextInput autoFocus accessibilityLabel={groups.title} placeholder={groups.title} value={title}
      maxLength={100} onChangeText={setTitle} editable={!busy} placeholderTextColor={colors.secondary} style={style} />
    <TextInput accessibilityLabel={groups.description} placeholder={groups.description}
      maxLength={1000} value={description} onChangeText={setDescription} multiline editable={!busy}
      style={{ ...style, minHeight: 96, textAlignVertical: 'top' }} placeholderTextColor={colors.secondary} />
    {feedback}
    <Action label={chat ? groups.save : groups.create} disabled={!title.trim()} busy={busy} onPress={submit} />
  </View>
}

export function Incoming({ select }: Select) {
  const { session, incoming, acceptInvite } = useChats()
  const { busy, run, feedback } = useGroupTask()
  const { colors } = useTheme()
  return <View style={{ gap: 16 }}>
    {feedback}
    {!incoming.data || incoming.isError
      ? <LoadState pending={incoming.isPending} retry={incoming.refetch} />
      : !incoming.data.items.length ? <Note>{groups.empty}</Note>
      : incoming.data.items.map(item => <View key={item.invite_id} style={{ gap: 12 }}>
        <View style={{ flexDirection: 'row', gap: 12, alignItems: 'center' }}>
          <Avatar name={item.title} />
          <View style={{ flex: 1, gap: 4 }}>
            <Label>{item.title}</Label>
            <Note>{groups.from(item.inviter.display_name, item.inviter.username)}</Note>
            <Note>{groups.expires(item.expires_at)}</Note>
          </View>
        </View>
        <View style={{ gap: 4,
          borderBottomColor: colors.divider, borderBottomWidth: 1, paddingBottom: 12 }}>
          <Action label={groups.accept} icon={Check} disabled={busy}
            onPress={() => run(() => acceptInvite(item.invite_id), select)} />
          <Option icon={X} label={groups.decline} disabled={busy}
            onPress={() => run(() => declineInvite(session.session_id, item.invite_id))} />
        </View>
      </View>)}
  </View>
}

export function Blocked() {
  const { session: { session_id: sessionId } } = useChats()
  const { data, isPending, isError, refetch } = useQuery({
    queryKey: ['groups', sessionId, 'blocks'], queryFn: ({ signal }) => blockedPeople(sessionId, signal),
    networkMode: 'always', retry: false, gcTime: 0,
  })
  const { busy, run, feedback } = useGroupTask()
  if (!data || isError) return <LoadState pending={isPending} retry={refetch} />
  return <View style={{ gap: 12 }}>
    {feedback}
    {!data.items.length && <Note>{groups.unblocked}</Note>}
    {data.items.map(person => <View key={person.account_id}>
      <Person person={person} />
      <Option icon={UserRoundCheck} label={groups.unblock} disabled={busy}
        onPress={() => run(() => setBlocked(sessionId, person.account_id, false))} />
    </View>)}
  </View>
}

export function BlockOption({ chat }: { chat: Chat }) {
  const { session, show } = useChats()
  const { busy, run, feedback } = useGroupTask()
  const peer = chat.peer
  if (!peer) return null
  return <>
    {feedback}
    <Option icon={chat.blocked_by_me ? UserRoundCheck : Ban} disabled={busy} danger={!chat.blocked_by_me}
      label={chat.blocked_by_me ? groups.unblock : groups.block}
      confirmation={chat.blocked_by_me ? undefined : groups.blockHint}
      onPress={() => run(() => setBlocked(session.session_id, peer.account_id, !chat.blocked_by_me), () => show(null))} />
  </>
}
