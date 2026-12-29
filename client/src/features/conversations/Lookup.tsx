import { useQuery } from '@tanstack/react-query'
import { MessageCircle, Phone, Search, UserPlus, Users } from 'lucide-react-native'
import { useEffect, useId, useRef, useState } from 'react'
import { Keyboard, Platform, View, useWindowDimensions } from 'react-native'
import { findProfile, type Chat, type Profile } from '../../api/chat'
import { chatCommands } from '../../api/groups'
import { publicProfile } from '../../api/profile'
import { ApiError } from '../../api/transport'
import { isIPhone } from '../../platform/apple'
import { username } from '../../sync/profile'
import { Avatar } from '../../ui/Avatar'
import { Action, AppText, Field, Loading, Notice } from '../../ui/controls'
import { ru } from '../../ui/strings'
import { useChats } from '../chatContext'
import { Note, Option } from '../groups/controls'
import { groupError, groups } from '../groups/strings'
import { SavedEntry } from './SavedEntry'
import { useRoomLauncher } from '../groupCalls/context'

function usePublicProfile(sessionId: string, id?: string) {
  return useQuery({
    queryKey: ['public-profile', sessionId, id], enabled: !!id, retry: false,
    networkMode: 'always', gcTime: 0,
    queryFn: ({ signal }) => publicProfile(sessionId, id!, signal),
  })
}

function Card({ person }: { person: Profile & { bio?: string | null } }) {
  return <View style={{ gap: 12 }}>
    <View style={{ flexDirection: 'row', gap: 12, alignItems: 'center' }}>
      <Avatar name={person.display_name} accountId={person.account_id} />
      <View style={{ flex: 1 }}>
        <AppText variant="headline">{person.display_name}</AppText>
        <AppText variant="callout" tone="secondary">@{person.username}</AppText>
      </View>
    </View>
    {!!person.bio && <AppText>{person.bio}</AppText>}
  </View>
}

// Historical mentions refer directly to the original account, irrespective of
// the current owner of the label in the message.
export function ProfileById({ select, id }: { select: (chat: Chat) => void; id: string }) {
  const { session, openDirect } = useChats()
  const profile = usePublicProfile(session.session_id, id)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const active = useRef(true)
  useEffect(() => { active.current = true; return () => { active.current = false } }, [])
  if (profile.isPending) return <Loading text={ru.profileLoading} />
  if (profile.isError) return <View style={{ gap: 16 }}>
    <Notice text={ru.profileUnavailable} />
    <Action label={ru.tryAgain} onPress={() => void profile.refetch()} />
  </View>
  return <View style={{ gap: 16 }}>
    <Card person={profile.data} />
    {!!error && <Notice text={error} />}
    {session.profile.account_id !== id && <Action label={ru.open} icon={MessageCircle} busy={busy} onPress={async () => {
      if (busy) return
      setBusy(true)
      try {
        const chat = await openDirect(id)
        if (active.current) select(chat)
      } catch (reason) { setError(groupError(reason)) }
      finally { setBusy(false) }
    }} />}
  </View>
}

export function Lookup({ select, inviteTo, initialName = '', link = false }: {
  select: (chat: Chat) => void; inviteTo?: Chat; initialName?: string; link?: boolean
}) {
  const { session, openDirect, show, reloadChats } = useChats()
  const [name, setName] = useState(initialName)
  const [peer, setPeer] = useState<Profile>()
  const details = usePublicProfile(session.session_id, peer?.account_id)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const errorID = useId()
  const { width, height, fontScale } = useWindowDimensions()
  const inlineSearch = isIPhone && !link && !inviteTo && !peer && width > height && height < 540 && fontScale <= 1.35
  const request = useRef<AbortController | null>(null)
  useEffect(() => {
    if (link) void submit()
    return () => request.current?.abort()
  }, [])
  async function submit(selected?: Profile) {
    if (busy) return
    const handle = username(name)
    if (!handle) return setError(ru.invalidName)
    const controller = new AbortController()
    request.current = controller
    setBusy(true)
    setError('')
    let verified = false
    try {
      if (!selected) setPeer(undefined)
      const result = await findProfile(session.session_id, handle, controller.signal)
      if (controller.signal.aborted) return
      if (!link && result.account_id === session.profile.account_id) {
        setPeer(undefined)
        return setError(ru.self)
      }
      setPeer(result)
      if (selected && result.account_id !== selected.account_id) return setError(ru.ownerChanged)
      verified = true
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
    } catch (reason) {
      if (controller.signal.aborted) return
      const status = reason instanceof ApiError ? reason.status : 0
      if (!verified) setPeer(undefined)
      setError(!verified && status === 404 ? (link || selected ? ru.nameUnavailable : ru.missing)
        : status === 503 ? ru.profileUnavailable : groupError(reason))
    } finally {
      if (!controller.signal.aborted) setBusy(false)
    }
  }
  // Never redirect a handle link to its previous owner's new name.
  const stale = peer && details.data && details.data.username !== peer.username
  const createCall = useRoomLauncher()
  const person = stale ? undefined : details.data ?? peer
  return <View style={{ gap: 16 }}>
    {!link && <>
      {!inviteTo && <SavedEntry />}
      {!inviteTo && <Option label={groups.createGroup} icon={Users} symbol="person.2" onPress={() => show('createGroup')} />}
      {!inviteTo && createCall && <Option label="Создать звонок" icon={Phone} symbol="phone" onPress={createCall} />}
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
    </>}
    {!!person && <Card person={person} />}
    {!!person && !!inviteTo && <Note>{groups.history}</Note>}
    {!!(error || stale) && <Notice text={error || ru.nameUnavailable} nativeID={errorID} />}
    {!inlineSearch && person?.account_id !== session.profile.account_id && <Action
      label={!person ? (link ? ru.tryAgain : ru.find) : inviteTo ? groups.inviteAction : ru.open}
      icon={!person ? Search : inviteTo ? UserPlus : MessageCircle} onPress={() => submit(person)}
      symbol={!person ? 'magnifyingglass' : inviteTo ? 'person.badge.plus' : 'bubble.left'}
      busy={busy} disabled={!name.trim()} />}
  </View>
}
