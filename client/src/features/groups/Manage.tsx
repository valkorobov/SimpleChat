import { useQuery } from '@tanstack/react-query'
import { Ban, Check, UserRoundCheck, X } from 'lucide-react-native'
import { useState } from 'react'
import { View } from 'react-native'
import type { Chat } from '../../api/chat'
import { blockedPeople, chatCommands, declineInvite, setBlocked } from '../../api/groups'
import { Avatar } from '../../ui/Avatar'
import { Action, Field, multilinePrompt, Separator } from '../../ui/controls'
import { layout, space } from '../../ui/metrics'
import { useSheetForm } from '../../ui/Sheet'
import { useChats } from '../chatContext'
import { Label, LoadState, Note, Option, Person, useGroupTask } from './controls'
import { groups } from './strings'

type Select = { select: (chat: Chat) => void }

export function GroupEditor({ chat, select }: Select & { chat?: Chat }) {
  const { session, show, createGroup } = useChats()
  const [original] = useState({ title: chat?.title ?? '', description: chat?.description ?? '' })
  const [title, setTitle] = useState(original.title)
  const [description, setDescription] = useState(original.description)
  const { busy, run, feedback } = useGroupTask()
  function submit() {
    const fields = { title: title.trim(), description: description.trim() || null }
    if (chat) void run(() => chatCommands(session.session_id, chat).edit(fields), () => show('chatInfo'))
    else void run(() => createGroup(fields.title, fields.description), select)
  }
  const label = chat ? groups.save : groups.create
  const sheet = useSheetForm({ label, submit, disabled: busy || !title.trim(),
    dirty: original.title !== title || original.description !== description })
  return <View style={{ gap: space.md }}>
    {!chat && <Note>{groups.about}</Note>}
    {sheet && <Label>{groups.title}</Label>}
    <Field autoFocus label={sheet ? undefined : groups.title} accessibilityLabel={groups.title} value={title}
      maxLength={100} onChangeText={setTitle} editable={!busy} />
    {sheet && <Label>{groups.description}</Label>}
    <Field {...(sheet ? multilinePrompt(groups.description, description) : { label: groups.description, multiline: true })}
      style={{ maxHeight: 200 }}
      maxLength={1000} value={description} onChangeText={setDescription} editable={!busy} />
    {feedback}
    {!sheet && <Action label={label} disabled={!title.trim()} busy={busy} onPress={submit} />}
  </View>
}

export function Incoming({ select }: Select) {
  const { session, incoming, acceptInvite } = useChats()
  const { busy, run, feedback } = useGroupTask()
  return <View style={{ gap: space.lg }}>
    {feedback}
    {!incoming.data || incoming.isError
      ? <LoadState loading="Загружаем приглашения" pending={incoming.isPending} retry={incoming.refetch} />
      : !incoming.data.items.length ? <Note>{groups.empty}</Note>
      : incoming.data.items.map(item => <View key={item.invite_id} style={{ gap: space.md }}>
        <View style={layout.row}>
          <Avatar name={item.title} />
          <View style={{ flex: 1, gap: space.xs }}>
            <Label>{item.title}</Label>
            <Note>{groups.from(item.inviter.display_name, item.inviter.username)}</Note>
            <Note>{groups.expires(item.expires_at)}</Note>
          </View>
        </View>
        <View style={{ gap: space.xs }}>
          <Action label={groups.accept} icon={Check} symbol="checkmark" disabled={busy}
            onPress={() => run(() => acceptInvite(item.invite_id), select)} />
          <Option icon={X} symbol="xmark" label={groups.decline} disabled={busy}
            onPress={() => run(() => declineInvite(session.session_id, item.invite_id))} />
        </View>
        <Separator />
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
  if (!data || isError) return <LoadState loading="Загружаем список заблокированных" pending={isPending} retry={refetch} />
  return <View style={{ gap: space.md }}>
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
    <Option icon={chat.blocked_by_me ? UserRoundCheck : Ban} symbol={chat.blocked_by_me ? 'person.badge.plus' : 'nosign'}
      disabled={busy} danger={!chat.blocked_by_me}
      label={chat.blocked_by_me ? groups.unblock : groups.block}
      confirmation={chat.blocked_by_me ? undefined : groups.blockHint}
      onPress={() => run(() => setBlocked(session.session_id, peer.account_id, !chat.blocked_by_me), () => show(null))} />
  </>
}
