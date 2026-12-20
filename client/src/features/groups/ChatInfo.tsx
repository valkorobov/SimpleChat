import { useQuery } from '@tanstack/react-query'
import { Archive, ArchiveRestore, Bell, BellOff, Crown, EyeOff, LogOut, Pencil, Pin, PinOff,
  ShieldCheck, ShieldMinus, Trash2, UserMinus, UserPlus, X } from 'lucide-react-native'
import { useEffect } from 'react'
import { View } from 'react-native'
import type { Chat } from '../../api/chat'
import { chatCommands, type Member } from '../../api/groups'
import { Avatar } from '../../ui/Avatar'
import { useChats } from '../chatContext'
import { AvatarEditor } from '../media/Picker'
import { Label, LoadState, Note, Option, Person, useGroupTask } from './controls'
import { BlockOption } from './Manage'
import { permissions } from './permissions'
import { groups } from './strings'

export function ChatInfo({ chat }: { chat: Chat }) {
  const { session, show } = useChats()
  const { busy, run, feedback } = useGroupTask()
  const commands = chatCommands(session.session_id, chat)
  const update = (fields: Parameters<typeof commands.preferences>[0]) =>
    run(() => commands.preferences(fields), () => show(null))
  return <View style={{ gap: 12 }}>
    <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12 }}>
      <Avatar name={chat.title} size={52} chat={chat} />
      <View style={{ flex: 1, gap: 4 }}>
        <Label>{chat.title}</Label>
        <Note>{chat.peer ? '@' + chat.peer.username : groups[chat.role]}</Note>
      </View>
    </View>
    {!!chat.description && <Note>{chat.description}</Note>}
    {feedback}
    <View>
      {chat.kind === 'group' && chat.role !== 'member' && <>
        <Option label={groups.invite} icon={UserPlus} onPress={() => show('invite')} />
        <Option label={groups.editGroup} icon={Pencil} onPress={() => show('editGroup')} />
        <AvatarEditor chat={chat} />
      </>}
      {!chat.archived && <Option label={chat.pinned_at ? groups.unpin : groups.pin}
        icon={chat.pinned_at ? PinOff : Pin} disabled={busy} onPress={() => update({ pinned: !chat.pinned_at })} />}
      <Option label={chat.muted ? groups.unmute : groups.mute} icon={chat.muted ? Bell : BellOff}
        disabled={busy} onPress={() => update({ muted: !chat.muted })} />
      <Option label={chat.archived ? groups.restore : groups.toArchive} icon={chat.archived ? ArchiveRestore : Archive}
        disabled={busy} onPress={() => update({ archived: !chat.archived })} />
      {chat.kind === 'direct' && <>
        <Option label={groups.hide} icon={EyeOff} disabled={busy} confirmation={groups.hideHint}
          onPress={() => update({ hidden: true })} />
        <BlockOption chat={chat} />
      </>}
    </View>
    {chat.kind === 'group' && <Roster chat={chat} />}
  </View>
}

export function Roster({ chat, selected }: { chat: Chat; selected?: string }) {
  const { session, show, leaving } = useChats()
  const { busy, run, feedback } = useGroupTask()
  const commands = chatCommands(session.session_id, chat)
  const { data, isPending, isError, refetch } = useQuery({
    queryKey: ['groups', session.session_id, chat.membership_id],
    queryFn: ({ signal }) => commands.members(signal), networkMode: 'always', retry: false, gcTime: 0,
  })
  const person = selected ? data?.items.find(entry => entry.account_id === selected) : undefined
  useEffect(() => {
    // The membership change can arrive before the removal request completes.
    if (selected && data && !person) show('chatInfo')
  }, [selected, data, person, show])

  if (!data || isError) return <LoadState pending={isPending} retry={refetch} />
  const me = session.profile.account_id
  const role = data.items.find(member => member.account_id === me)?.role
  if (!role) return <Note>{groups.accessLost}</Note>
  if (selected) {
    return person ? <MemberActions chat={chat} role={role} person={person} /> : <Note>{groups.notMember}</Note>
  }

  function exit() {
    leaving.add(chat.membership_id)
    void run(async () => {
      try {
        await (role === 'owner' ? commands.close() : commands.leave())
      } catch (reason) {
        leaving.delete(chat.membership_id)
        throw reason
      }
    }, () => show(null))
  }

  return <>
    {feedback}
    {role !== 'member' && data.invites.length > 0 && <>
      <Label>{groups.pending}</Label>
      {data.invites.map(invite => <View key={invite.invite_id}>
        <Person person={invite.recipient} subtitle={groups.expires(invite.expires_at)} />
        <Option label={groups.revoke} icon={X} disabled={busy} danger
          onPress={() => run(() => commands.revoke(invite.invite_id))} />
      </View>)}
    </>}
    <Label>{groups.people(data.items.length)}</Label>
    {role === 'owner' && data.items.length > 1 && <Note>{groups.successor}</Note>}
    {data.items.map(member => {
      const { remove } = permissions(role, me, member)
      return <Person key={member.account_id} person={member} subtitle={groups[member.role]}
        onPress={remove ? () => show({ memberId: member.account_id }) : undefined} />
    })}
    {role !== 'owner'
      ? <Option label={groups.leave} icon={LogOut} disabled={busy} danger
          confirmation={groups.leaveHint} onPress={exit} />
      : data.items.length === 1 && <Option label={groups.close} icon={Trash2} disabled={busy} danger
          confirmation={groups.closeHint} onPress={exit} />}
  </>
}

function MemberActions({ chat, role, person }: { chat: Chat; role: Chat['role']; person: Member }) {
  const { session, show } = useChats()
  const { busy, run, feedback } = useGroupTask()
  const { manage, remove } = permissions(role, session.profile.account_id, person)
  const commands = chatCommands(session.session_id, chat)
  const id = person.account_id
  const admin = person.role === 'admin'
  const done = () => show('chatInfo')
  return <View style={{ gap: 12 }}>
    <Person person={person} subtitle={groups[person.role]} />
    {feedback}
    {manage && <>
      <Option label={admin ? groups.demote : groups.assign} icon={admin ? ShieldMinus : ShieldCheck} disabled={busy}
        onPress={() => run(() => commands.changeRole(id, admin ? 'member' : 'admin'), done)} />
      <Option label={groups.transfer} icon={Crown} disabled={busy} confirmation={groups.transferHint(person.username)}
        onPress={() => run(() => commands.transfer(id), done)} />
    </>}
    {remove ? <Option label={groups.remove} icon={UserMinus} disabled={busy} danger
      confirmation={groups.removeHint(person.username)} confirmLabel={groups.removeAction}
      onPress={() => run(() => commands.remove(id), done)} /> : <Note>{groups.noRights}</Note>}
  </View>
}
