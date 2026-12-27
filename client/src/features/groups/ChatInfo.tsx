import { Archive, ArchiveRestore, Bell, BellOff, Crown, EyeOff, Info, LogOut, Pencil, Pin, PinOff,
  ShieldCheck, ShieldMinus, Trash2, UserMinus, UserPlus, X } from 'lucide-react-native'
import { Fragment, useEffect } from 'react'
import { Pressable, View, useWindowDimensions } from 'react-native'
import type { Chat } from '../../api/chat'
import { chatCommands, type Member } from '../../api/groups'
import { isIOS } from '../../platform/apple'
import { Avatar } from '../../ui/Avatar'
import { ActionGroup, AppText, Separator } from '../../ui/controls'
import { nativeActions } from '../../ui/interactions'
import { radius, space } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import type { ContextAction } from '../../ui/platformTypes'
import { useTheme } from '../../ui/theme'
import { useChats, type MemberMode } from '../chatContext'
import { chatShortcuts } from '../conversationList'
import { AvatarEditor } from '../media/Picker'
import { InfoPresence } from '../presence'
import { Confirmation, Label, LoadState, Note, Option, Person, Section, useGroupTask } from './controls'
import { BlockOption } from './Manage'
import { permissions } from './permissions'
import { groups } from './strings'
import { useMembers } from './useMembers'

const shortcutIcons = {
  pin: Pin, 'pin.slash': PinOff, bell: Bell, 'bell.slash': BellOff, archivebox: Archive, 'tray.and.arrow.up': ArchiveRestore,
}

export function ChatInfo({ chat, quick = false }: { chat: Chat; quick?: boolean }) {
  const { session, show } = useChats()
  const { colors } = useTheme()
  const { width, fontScale } = useWindowDimensions()
  const { busy, run, feedback } = useGroupTask()
  const commands = chatCommands(session.session_id, chat)
  const update = (fields: Parameters<typeof commands.preferences>[0]) =>
    run(() => commands.preferences(fields), () => show(null))
  const compact = isIOS && fontScale <= 1.15 && width >= 360
  const subtitle = chat.kind === 'saved' ? 'Личные заметки и файлы' : chat.peer ? '@' + chat.peer.username : groups[chat.role]
  return <View style={{ gap: quick ? space.xs : isIOS ? space.lg : space.md }}>
    {quick ? <Separator /> : isIOS ? <View style={{ alignItems: 'center', gap: space.xs }}>
      <Avatar name={chat.title} size={80} chat={chat} />
      <AppText variant="title" accessibilityRole="header" style={{ textAlign: 'center', marginTop: space.sm }}>
        {chat.title}
      </AppText>
      {chat.peer && <InfoPresence chat={chat} />}
      <Note>{subtitle}</Note>
    </View> : <View style={{ flexDirection: 'row', alignItems: 'center', gap: space.md }}>
      <Avatar name={chat.title} size={52} chat={chat} />
      <View style={{ flex: 1, gap: space.xs }}>
        <Label>{chat.title}</Label>
        {chat.peer && <InfoPresence chat={chat} />}
        <Note>{subtitle}</Note>
      </View>
    </View>}
    {!quick && !!chat.description && <Note>{chat.description}</Note>}
    {feedback}
    <View style={compact && { flexDirection: 'row', gap: space.sm }}>
      {chatShortcuts(chat).map(({ name, label, fields, symbol }) => {
        if (!compact) return <Option key={name} label={label} symbol={symbol} icon={shortcutIcons[symbol]}
          disabled={busy} onPress={() => update(fields)} />
        const title = name === 'mute' ? chat.muted ? groups.soundOn : groups.soundOff
          : name === 'archive' && chat.archived ? groups.unarchive : label
        return <Pressable key={name} accessibilityLabel={label} accessibilityRole="button"
          disabled={busy} onPress={() => update(fields)} style={({ pressed }) => ({
            flex: 1, alignItems: 'center', justifyContent: 'center', gap: space.xs, paddingVertical: space.md,
            backgroundColor: pressed ? colors.pressed : colors.surface, borderRadius: radius.button,
          })}>
          <SymbolIcon icon={shortcutIcons[symbol]} symbol={symbol} size={22} color={colors.accent} />
          <AppText tone="accent" variant="caption" style={{ fontWeight: '600' }}>{title}</AppText>
        </Pressable>
      })}
    </View>
    {quick && <Separator />}
    {chat.kind === 'direct' && <Section>
      <Option label={groups.hide} icon={EyeOff} symbol="eye.slash" disabled={busy} confirmation={groups.hideHint}
        onPress={() => update({ hidden: true })} />
      <BlockOption chat={chat} />
    </Section>}
    {chat.kind === 'group' && (quick
      ? <Option label={groups.chatInfo} icon={Info} onPress={() => show('chatInfo')} />
      : <Roster chat={chat} />)}
  </View>
}

export function Roster({ chat, selected, mode }: { chat: Chat; selected?: string; mode?: MemberMode }) {
  const { session, show, leaving } = useChats()
  const { busy, run, feedback } = useGroupTask()
  const commands = chatCommands(session.session_id, chat)
  const { data, role, pending, retry } = useMembers(chat)
  const me = session.profile.account_id
  const person = selected ? data?.items.find(entry => entry.account_id === selected) : undefined
  const allowed = role && person && permissions(role, me, person)
  const permitted = allowed && (mode === 'transfer' ? allowed.manage : allowed.remove)
  useEffect(() => {
    // A membership event can arrive before a removal or transfer request completes.
    if (selected && data && !permitted) show('chatInfo')
  }, [selected, data, permitted, show])

  if (!data) return <LoadState loading="Загружаем участников группы" pending={pending} retry={retry} />
  if (!role) return <Note>{groups.noRights}</Note>
  if (selected) {
    return person && permitted ? <MemberActions chat={chat} role={role} person={person} mode={mode} /> : null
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

  function actions(member: Member, manage: boolean) {
    const id = member.account_id
    const admin = member.role === 'admin'
    const items: ContextAction[] = []
    if (manage) items.push({
      id: admin ? 'demote' : 'assign', title: admin ? groups.demote : groups.assign,
      symbol: admin ? 'shield.slash' : 'checkmark.shield',
      run: () => run(() => commands.changeRole(id, admin ? 'member' : 'admin')),
    }, {
      id: 'transfer', title: groups.transfer, symbol: 'crown', run: () => show({ memberId: id, mode: 'transfer' }),
    })
    items.push({ id: 'remove', title: groups.remove, symbol: 'person.badge.minus', destructive: true,
      run: () => show({ memberId: id, mode: 'remove' }) })
    return items
  }

  return <>
    {feedback}
    {role !== 'member' && <Section>
      <Option label={groups.invite} icon={UserPlus} symbol="person.badge.plus" onPress={() => show('invite')} />
      <Option label={groups.editGroup} icon={Pencil} symbol="pencil" onPress={() => show('editGroup')} />
      <AvatarEditor chat={chat} />
    </Section>}
    {role !== 'member' && data.invites.length > 0 && <>
      <Label>{groups.pending}</Label>
      <Section>{data.invites.map(invite => <View key={invite.invite_id}>
        <Person person={invite.recipient} subtitle={groups.expires(invite.expires_at)} />
        <Option label={groups.revoke} icon={X} symbol="xmark.circle" disabled={busy} danger
          onPress={() => run(() => commands.revoke(invite.invite_id))} />
      </View>)}</Section>
    </>}
    <Label>{groups.people(data.items.length)}</Label>
    <Section>{data.items.map((member, index) => {
      const { manage, remove } = permissions(role, me, member)
      return <Fragment key={member.account_id}>
        {isIOS && index > 0 && <View style={{ marginLeft: 64 }}><Separator /></View>}
        <Person person={member} subtitle={groups[member.role]}
          actions={nativeActions && remove && !busy ? actions(member, manage) : undefined}
          onPress={remove && !busy ? () => show({ memberId: member.account_id }) : undefined} />
      </Fragment>
    })}</Section>
    {role === 'owner' && data.items.length > 1 ? <Note>{groups.successor}</Note>
      : <Section>{role === 'owner'
        ? <Option label={groups.close} icon={Trash2} symbol="trash" disabled={busy} danger
            confirmation={groups.closeHint} onPress={exit} />
        : <Option label={groups.leave} icon={LogOut} symbol="rectangle.portrait.and.arrow.right" disabled={busy} danger
            confirmation={groups.leaveHint} onPress={exit} />}
      </Section>}
  </>
}

function MemberActions({ chat, role, person, mode }: {
  chat: Chat; role: Chat['role']; person: Member; mode?: MemberMode
}) {
  const { session, show } = useChats()
  const { busy, run, feedback } = useGroupTask()
  const { manage, remove } = permissions(role, session.profile.account_id, person)
  const commands = chatCommands(session.session_id, chat)
  const id = person.account_id
  const admin = person.role === 'admin'
  const done = () => show('chatInfo')
  const transfer = () => run(() => commands.transfer(id), done)
  const exclude = () => run(() => commands.remove(id), done)
  return <View style={{ gap: space.md }}>
    <Section><Person person={person} subtitle={groups[person.role]} /></Section>
    {feedback}
    {mode === 'transfer' && manage ? <Confirmation label={groups.transfer} disabled={busy}
      detail={groups.transferHint(person.username)} cancel={done} onPress={transfer} />
      : mode === 'remove' && remove ? <Confirmation label={groups.removeAction} disabled={busy} danger
        detail={groups.removeHint(person.username)} cancel={done} onPress={exclude} />
      : <Section><ActionGroup>
        {manage && <>
          <Option label={admin ? groups.demote : groups.assign} icon={admin ? ShieldMinus : ShieldCheck}
            symbol={admin ? 'shield.slash' : 'checkmark.shield'} disabled={busy}
            onPress={() => run(() => commands.changeRole(id, admin ? 'member' : 'admin'), done)} />
          <Option label={groups.transfer} icon={Crown} symbol="crown" disabled={busy}
            confirmation={groups.transferHint(person.username)} onPress={transfer} />
        </>}
        {remove && <Option label={groups.remove} icon={UserMinus} symbol="person.badge.minus" disabled={busy} danger
          confirmation={groups.removeHint(person.username)} confirmLabel={groups.removeAction} onPress={exclude} />}
      </ActionGroup></Section>}
  </View>
}
