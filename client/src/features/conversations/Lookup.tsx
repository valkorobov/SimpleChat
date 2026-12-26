import { MessageCircle, Search, UserPlus, Users } from 'lucide-react-native'
import { useEffect, useId, useRef, useState } from 'react'
import { Keyboard, Platform, View, useWindowDimensions } from 'react-native'
import { findProfile, type Chat, type Profile } from '../../api/chat'
import { chatCommands } from '../../api/groups'
import { ApiError } from '../../api/transport'
import { isIPhone } from '../../platform/apple'
import { Avatar } from '../../ui/Avatar'
import { Action, AppText, Field, Notice } from '../../ui/controls'
import { ru } from '../../ui/strings'
import { useChats } from '../chatContext'
import { Note, Option } from '../groups/controls'
import { groupError, groups } from '../groups/strings'

export function Lookup({ select, inviteTo, initialName = '' }: {
  select: (chat: Chat) => void; inviteTo?: Chat; initialName?: string
}) {
  const { session, openDirect, show, reloadChats } = useChats()
  const [name, setName] = useState(initialName)
  const [peer, setPeer] = useState<Profile>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const errorID = useId()
  const { width, height, fontScale } = useWindowDimensions()
  const inlineSearch = isIPhone && !inviteTo && !peer && width > height && height < 540 && fontScale <= 1.35
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])
  async function submit(selected?: Profile) {
    if (busy) return
    const handle = name.trim().replace(/^@/, '')
    if (!/^[a-zA-Z0-9_]{4,32}$/.test(handle)) return setError(ru.invalidName)
    const controller = new AbortController()
    request.current = controller
    setBusy(true)
    setError('')
    try {
      if (selected) {
        if (inviteTo) {
          await chatCommands(session.session_id, inviteTo).invite(selected.account_id)
          reloadChats()
          if (!controller.signal.aborted) show('chatInfo')
          return
        }
        const chat = await openDirect(selected.account_id)
        if (!controller.signal.aborted) select(chat)
        return
      }
      setPeer(undefined)
      const result = await findProfile(session.session_id, handle, controller.signal)
      if (controller.signal.aborted) return
      if (result.account_id === session.profile.account_id) setError(ru.self)
      else setPeer(result)
    } catch (reason) {
      if (controller.signal.aborted) return
      const status = reason instanceof ApiError ? reason.status : 0
      setError(!selected && status === 404 ? ru.missing : groupError(reason))
    } finally {
      if (!controller.signal.aborted) setBusy(false)
    }
  }
  return <View style={{ gap: 16 }}>
    {!inviteTo && <Option label={groups.createGroup} icon={Users} symbol="person.2" onPress={() => show('createGroup')} />}
    <AppText tone="secondary">{ru.searchInfo}</AppText>
    <Field icon={Search} symbol="magnifyingglass" invalid={!!error} autoFocus autoCapitalize="none" autoCorrect={false} returnKeyType="search"
      placeholder={ru.username} accessibilityLabel={ru.search} label={Platform.OS === 'web' ? ru.search : undefined}
      aria-describedby={error ? errorID : undefined}
      trailing={inlineSearch && <Action label={ru.find} disabled={!name.trim()} busy={busy}
        onPress={() => { Keyboard.dismiss(); void submit() }} />}
      value={name} editable={!busy || !peer} onChangeText={value => {
        request.current?.abort()
        setBusy(false)
        setName(value)
        setPeer(undefined)
        setError('')
      }}
      onSubmitEditing={() => submit()} />
    {!!peer && <View style={{ flexDirection: 'row', gap: 12, alignItems: 'center' }}>
      <Avatar name={peer.display_name} accountId={peer.account_id} />
      <View style={{ flex: 1 }}>
        <AppText variant="headline">{peer.display_name}</AppText>
        <AppText variant="callout" tone="secondary">@{peer.username}</AppText>
      </View>
    </View>}
    {!!peer && !!inviteTo && <Note>{groups.history}</Note>}
    {!!error && <Notice text={error} nativeID={errorID} />}
    {!inlineSearch && <Action label={!peer ? ru.find : inviteTo ? groups.inviteAction : ru.open}
      icon={!peer ? Search : inviteTo ? UserPlus : MessageCircle} onPress={() => submit(peer)}
      symbol={!peer ? 'magnifyingglass' : inviteTo ? 'person.badge.plus' : 'bubble.left'}
      busy={busy} disabled={!name.trim()} />}
  </View>
}
