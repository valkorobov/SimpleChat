import { useRouter } from 'expo-router'
import { Archive, Ban, Bell, BellOff, ChevronLeft, ChevronRight, KeyRound, LogOut, Mail, MessageCircle, MessageSquarePlus,
  MonitorSmartphone, Pin, Search, Settings, ShieldCheck, UserPlus, Users, X } from 'lucide-react-native'
import { useEffect, useMemo, useRef, useState } from 'react'
import { ActivityIndicator, AppState, FlatList, KeyboardAvoidingView, Modal, Platform, Pressable,
  ScrollView, Text, TextInput, View, type ScrollViewInstance } from 'react-native'
import { findProfile, type Chat, type Profile } from '../api/chat'
import { chatCommands } from '../api/groups'
import { api, ApiError } from '../api/transport'
import { Avatar } from '../ui/Avatar'
import { Action, Center, IconButton } from '../ui/controls'
import { localTime, ru } from '../ui/strings'
import { ThemeSwitch } from '../ui/ThemeSwitch'
import { useTheme } from '../ui/theme'
import { ChatContext, useChats, type ChatDialog, type ChatPanel } from './chatContext'
import { ChatRowButton } from './ChatRowButton'
import { chatForActions, withSecurity, type Conversation } from './conversationList'
import { Devices } from './devices'
import { SecuritySettings } from './factors'
import { Emergency } from './approvals/Emergency'
import { NotificationSettings } from './notifications'
import { RecoverySettings } from './recovery'
import { ChatInfo, Roster } from './groups/ChatInfo'
import { Note, Option } from './groups/controls'
import { Blocked, GroupEditor, Incoming } from './groups/Manage'
import { groupError, groups } from './groups/strings'
import { SecurityDetail, SecurityJournal, SecurityRow, useSecurityPreview } from './security'
import { MessageMenu } from './thread/MessageMenu'
import { Viewer } from './media/Attachment'
import { AvatarEditor } from './media/Picker'
import { strings as messages } from './thread/strings'

export { ChatContext, useChats, type ChatDialog } from './chatContext'
const titles = { ...ru, ...groups }

function Row({ item, select }: { item: Chat; select: (chat: Chat) => void }) {
  const { colors } = useTheme()
  const { session } = useChats()
  const last = item.last_message
  return <ChatRowButton key={item.membership_id} item={item} select={select}>
    <Avatar name={item.title} size={48} chat={item} />
    <View style={{ flex: 1, gap: 4 }}>
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8 }}>
        <Text numberOfLines={1} style={{ color: colors.text, fontSize: 16, fontWeight: '600', flex: 1 }}>
          {item.title}
        </Text>
        {item.pinned_at && <Pin accessibilityLabel={groups.pinned} size={14} color={colors.accent} />}
        {item.muted && <BellOff accessibilityLabel={groups.muted} size={14} color={colors.secondary} />}
        {!!last && <Text style={{ color: colors.secondary, fontSize: 13 }}>{localTime(last.created_at)}</Text>}
      </View>
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8 }}>
        <Text numberOfLines={1} style={{ color: colors.secondary, fontSize: 15, lineHeight: 22, flex: 1 }}>
          {last?.deleted_at ? '' : last?.sender_id === session.profile.account_id ? ru.you + ': '
            : item.kind === 'group' && last ? (last.author?.display_name || groups.member) + ': ' : ''}
          {last?.deleted_at ? messages.deleted : last ? last.text.replace(/\s+/g, ' ') : ru.noMessages}
        </Text>
        {item.unread_count > 0 && <View style={{ minWidth: 22, paddingHorizontal: 6,
          borderRadius: 12, alignItems: 'center', backgroundColor: colors.accent }}>
          <Text accessibilityLabel={ru.unread(item.unread_count)}
            style={{ color: colors.onAccent, lineHeight: 22, fontSize: 13, fontWeight: '600' }}>
            {item.unread_count}
          </Text>
        </View>}
      </View>
    </View>
  </ChatRowButton>
}

function Lookup({ select, inviteTo }: { select: (chat: Chat) => void; inviteTo?: Chat }) {
  const { colors } = useTheme()
  const { session, openDirect, show, reloadChats } = useChats()
  const [name, setName] = useState('')
  const [peer, setPeer] = useState<Profile>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])
  async function submit() {
    if (busy) return
    const handle = name.trim().replace(/^@/, '')
    if (!/^[a-zA-Z0-9_]{4,32}$/.test(handle)) return setError(ru.missing)
    const controller = new AbortController()
    request.current = controller
    setBusy(true)
    setError('')
    try {
      if (peer) {
        if (inviteTo) {
          await chatCommands(session.session_id, inviteTo).invite(peer.account_id)
          reloadChats()
          if (!controller.signal.aborted) show('chatInfo')
          return
        }
        const chat = await openDirect(peer.account_id)
        if (!controller.signal.aborted) select(chat)
        return
      }
      const result = await findProfile(session.session_id, handle, controller.signal)
      if (controller.signal.aborted) return
      if (result.account_id === session.profile.account_id) setError(ru.self)
      else setPeer(result)
    } catch (reason) {
      if (controller.signal.aborted) return
      const status = reason instanceof ApiError ? reason.status : 0
      setError(!peer && status === 404 ? ru.missing : groupError(reason))
    } finally {
      if (!controller.signal.aborted) setBusy(false)
    }
  }
  return <View style={{ gap: 16 }}>
    {!inviteTo && <Option label={groups.createGroup} icon={Users} onPress={() => show('createGroup')} />}
    <Text style={{ color: colors.secondary, fontSize: 16, lineHeight: 22 }}>{ru.searchInfo}</Text>
    <TextInput autoFocus autoCapitalize="none" autoCorrect={false} returnKeyType="search"
      placeholder={ru.username} placeholderTextColor={colors.secondary} accessibilityLabel={ru.search}
      value={name} onChangeText={value => {
        request.current?.abort()
        setBusy(false)
        setName(value)
        setPeer(undefined)
        setError('')
      }}
      onSubmitEditing={submit} style={{ minHeight: 48, paddingHorizontal: 14, fontSize: 16,
        color: colors.text, borderRadius: 12, borderWidth: 1, borderColor: colors.outline }} />
    {!!peer && <View style={{ flexDirection: 'row', gap: 12, alignItems: 'center' }}>
      <Avatar name={peer.display_name} accountId={peer.account_id} />
      <View style={{ flex: 1 }}>
        <Text style={{ color: colors.text, fontSize: 17, fontWeight: '600' }}>{peer.display_name}</Text>
        <Text style={{ color: colors.secondary, fontSize: 15 }}>@{peer.username}</Text>
      </View>
    </View>}
    {!!peer && !!inviteTo && <Note>{groups.history}</Note>}
    {!!error && <Text accessibilityRole="alert" style={{ color: colors.danger, fontSize: 16 }}>{error}</Text>}
    <Action label={!peer ? ru.find : inviteTo ? groups.inviteAction : ru.open}
      icon={!peer ? Search : inviteTo ? UserPlus : MessageCircle} onPress={submit}
      busy={busy} disabled={!name.trim()} />
  </View>
}

const sections = [
  { key: 'factors', icon: KeyRound },
  { key: 'notifications', icon: Bell },
  { key: 'devices', icon: MonitorSmartphone },
  { key: 'journal', icon: ShieldCheck },
  { key: 'blocked', icon: Ban },
] as const

function Preferences() {
  const { colors } = useTheme()
  const { session: { profile }, show, avatar } = useChats()
  const [error, setError] = useState(false)
  const [busy, setBusy] = useState(false)
  async function logout() {
    setBusy(true)
    try { await api.logout() }
    catch { setError(true); setBusy(false) }
  }
  return <View style={{ gap: 16 }}>
    <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12 }}>
      <Avatar name={profile.display_name} size={56} accountId={profile.account_id} revision={avatar} />
      <View style={{ flex: 1 }}>
        <Text style={{ color: colors.text, fontWeight: '600', fontSize: 18 }}>{profile.display_name}</Text>
        <Text style={{ color: colors.secondary, fontSize: 15 }}>@{profile.username}</Text>
      </View>
    </View>
    <AvatarEditor />
    <Text style={{ color: colors.secondary, fontSize: 15, fontWeight: '600', marginTop: 8 }}>{ru.theme}</Text>
    <ThemeSwitch expanded />
    <View style={{ borderTopColor: colors.divider, borderTopWidth: 1, paddingTop: 8 }}>
      {sections.map(({ key, icon: Icon }) => <Pressable key={key} accessibilityRole="button"
        accessibilityLabel={titles[key]} disabled={busy} onPress={() => show(key)}
        style={({ pressed }) => ({ flexDirection: 'row', alignItems: 'center', gap: 12, minHeight: 48,
          paddingHorizontal: 12, borderRadius: 12, backgroundColor: pressed ? colors.sent : colors.surface })}>
        <Icon size={20} color={colors.accent} />
        <View style={{ flex: 1 }}>
          <Text style={{ color: colors.text, fontSize: 16 }}>{titles[key]}</Text>
          {key === 'factors' && <Text style={{ color: colors.secondary, fontSize: 14 }}>TOTP, Passkey и пароль</Text>}
        </View>
        <ChevronRight size={18} color={colors.secondary} />
      </Pressable>)}
    </View>
    {error && <Text accessibilityRole="alert" style={{ color: colors.danger }}>{ru.logoutFailed}</Text>}
    <Pressable accessibilityRole="button" disabled={busy} onPress={logout}
      style={{ minHeight: 48, alignItems: 'center', flexDirection: 'row', gap: 12,
        paddingHorizontal: 12, borderTopColor: colors.divider, borderTopWidth: 1 }}>
      <LogOut size={20} color={colors.danger} />
      <Text style={{ color: colors.danger, fontSize: 16, flex: 1 }}>{ru.logout}</Text>
    </Pressable>
  </View>
}

function useSelectChat() {
  const router = useRouter()
  const { chat, securitySelected, wide, show, dismissNotice } = useChats()
  return (item: Conversation) => {
    show(null)
    dismissNotice()
    if (item.kind === 'system' ? securitySelected : item.chat_id === chat?.chat_id) return
    const path = '/chats/' + (item.kind === 'system' ? 'security' : item.chat_id)
    if (wide && (chat || securitySelected)) router.replace(path)
    else router.push(path)
  }
}

export function Chats() {
  const { colors } = useTheme()
  const { chats, session, avatar, loadingChats, chatsError, reloadChats, show, incoming, accessLost, dismissNotice } = useChats()
  const [archive, setArchive] = useState(false)
  const { latest } = useSecurityPreview()
  const rows = useMemo(() => withSecurity(chats, latest?.created_at, archive), [chats, latest?.created_at, archive])
  const invitations = incoming.data?.items.length ?? 0
  const archived = chats.filter(row => row.archived && !row.hidden)
  const select = useSelectChat()
  const write = () => show('write')
  return <View style={{ flex: 1, backgroundColor: colors.surface }}>
    <View style={{ flexDirection: 'row', alignItems: 'center', paddingHorizontal: 16, paddingVertical: 12,
      borderBottomColor: colors.divider, borderBottomWidth: 1 }}>
      {archive && <IconButton icon={ChevronLeft} onPress={() => setArchive(false)} label={ru.back} />}
      <Text accessibilityRole="header" style={{ flex: 1, fontSize: 24, fontWeight: '700', color: colors.text }}>
        {archive ? groups.archive : ru.chats}
      </Text>
      <IconButton icon={Settings} onPress={() => show('settings')} label={ru.settings} />
      <IconButton icon={MessageSquarePlus} onPress={write} label={ru.write} />
    </View>
    {accessLost && <View style={{ paddingLeft: 16, alignItems: 'center', flexDirection: 'row', gap: 8 }}>
      <Text accessibilityRole="alert" style={{ flex: 1, color: colors.danger, fontSize: 16 }}>{groups.accessLost}</Text>
      <IconButton label={ru.close} icon={X} onPress={dismissNotice} />
    </View>}
    {!archive && (invitations > 0 || incoming.isError) &&
      <ListLink icon={Mail} label={groups.incoming} count={invitations} onPress={() => show('incoming')} />}
    {!archive && archived.length > 0 && <ListLink icon={Archive} label={groups.archive}
      count={archived.reduce((sum, item) => sum + item.unread_count, 0)} onPress={() => setArchive(true)} />}
    {loadingChats ? <ActivityIndicator style={{ flex: 1 }} color={colors.accent} />
      : chatsError && !rows.length
      ? <Center text={chatsError} action={{ label: ru.tryAgain, onPress: reloadChats }} />
      : !rows.length && archive ? <Center icon={Archive} text={groups.archiveEmpty} />
      : !rows.length
      ? <Center icon={MessageCircle} text={ru.noChats} subtitle={ru.start}
          action={{ label: ru.findPerson, icon: Search, onPress: write }} />
      : <FlatList data={rows} contentContainerStyle={{ paddingVertical: 8 }}
          keyExtractor={item => item.kind === 'system' ? 'security:' + session.profile.account_id : item.chat_id}
          renderItem={({ item }) => item.kind === 'system'
            ? <SecurityRow onPress={() => select(item)} /> : <Row item={item} select={select} />}
          ListHeaderComponent={chatsError ? <Pressable onPress={reloadChats} accessibilityRole="button">
            <Text style={{ padding: 16, color: colors.danger }}>{chatsError} · {ru.tryAgain}</Text>
          </Pressable> : undefined} />}
    <Pressable accessibilityRole="button" onPress={() => show('settings')}
      style={{ flexDirection: 'row', padding: 16, gap: 12, borderTopWidth: 1, borderColor: colors.divider,
        alignItems: 'center' }}>
      <Avatar name={session.profile.display_name} size={40} accountId={session.profile.account_id} revision={avatar} />
      <View style={{ flex: 1 }}>
        <Text numberOfLines={1} style={{ color: colors.text, fontWeight: '600', fontSize: 16 }}>
          {session.profile.display_name}
        </Text>
        <Text numberOfLines={1} style={{ color: colors.secondary, fontSize: 13 }}>@{session.profile.username}</Text>
      </View>
    </Pressable>
  </View>
}

function ListLink({ icon: Icon, label, count, onPress }: {
  icon: typeof Mail; label: string; count: number; onPress: () => void
}) {
  const { colors } = useTheme()
  return <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel={label}
    style={({ pressed }) => ({ flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 20,
      minHeight: 48, borderBottomWidth: 1, borderColor: colors.divider,
      backgroundColor: pressed ? colors.sent : colors.surface })}>
    <Icon color={colors.accent} size={20} />
    <Text style={{ flex: 1, fontSize: 16, fontWeight: '500', color: colors.text }}>{label}</Text>
    {count > 0 && <Text style={{ fontSize: 15, fontWeight: '600', color: colors.accent }}>{count}</Text>}
    <ChevronRight color={colors.secondary} size={18} />
  </Pressable>
}

export function ChatDialogHost() {
  const { dialog } = useChats()
  return dialog && typeof dialog === 'object' && 'rowMembershipId' in dialog
    ? <RowDialog key={dialog.rowMembershipId} membershipId={dialog.rowMembershipId} />
    : <DialogContent dialog={dialog} />
}

// Scope the existing info screen and its submenus to the pressed row. The open
// thread and its unread cursor stay untouched even in the two-column layout.
function RowDialog({ membershipId }: { membershipId: string }) {
  const state = useChats()
  const [dialog, setDialog] = useState<ChatPanel>('chatInfo')
  const chat = chatForActions(state.chats, membershipId)
  const { show } = state
  useEffect(() => { if (!chat) show(null) }, [chat, show])
  if (!chat) return null
  const navigate = (next: ChatDialog) => {
    if (!next || (typeof next === 'object' && 'rowMembershipId' in next)) show(next)
    else setDialog(next)
  }
  return <ChatContext.Provider value={{ ...state, chat, dialog, show: navigate }}>
    <DialogContent dialog={dialog} />
  </ChatContext.Provider>
}

function DialogContent({ dialog }: { dialog: ChatPanel }) {
  const { colors } = useTheme()
  const { show, session, chat } = useChats()
  const select = useSelectChat()
  // A native modal is presented above SessionGate's privacy cover.
  const [hidden, setHidden] = useState(false)
  const scroll = useRef<ScrollViewInstance>(null)
  useEffect(() => {
    if (Platform.OS !== 'ios') return
    setHidden(AppState.currentState !== 'active')
    const subscription = AppState.addEventListener('change', state => setHidden(state !== 'active'))
    return () => subscription.remove()
  }, [])
  if (!dialog) return null
  if (typeof dialog === 'object' && 'attachmentId' in dialog) return <Viewer id={dialog.attachmentId} hidden={hidden} />
  const close = () => show(null)
  const member = typeof dialog === 'object' && 'memberId' in dialog
  const parent = dialog === 'recovery' || dialog === 'emergency' ? 'factors'
    : dialog === 'devices' || dialog === 'journal' || dialog === 'blocked' || dialog === 'factors' || dialog === 'notifications' ? 'settings'
    : dialog === 'createGroup' ? 'write'
    : dialog === 'invite' || dialog === 'editGroup' || member ? 'chatInfo' : null
  const message = typeof dialog === 'object' && 'messageId' in dialog
  const title = typeof dialog === 'object' ? member ? groups.member : message ? messages.menu : ru.event : titles[dialog]
  const key = typeof dialog !== 'object' ? dialog : member ? dialog.memberId : message ? dialog.messageId : dialog.eventId
  const back = () => show(parent)
  const restricted = parent === 'chatInfo' && chat?.role === 'member'
  return <Modal visible transparent onRequestClose={back}>
    <KeyboardAvoidingView behavior={Platform.OS === 'ios' ? 'padding' : undefined}
      style={{ flex: 1, justifyContent: 'center', alignItems: 'center', padding: 16 }}>
      <Pressable onPress={close} accessible={false} style={{ position: 'absolute', inset: 0,
        backgroundColor: 'rgba(7,24,17,0.42)' }} />
      <View accessibilityViewIsModal style={{ backgroundColor: colors.surface, maxWidth: parent || dialog === 'chatInfo' ? 460 : 400, maxHeight: '90%',
        borderRadius: 20, width: '100%', padding: 20, gap: 12 }}>
        <View style={{ flexDirection: 'row', alignItems: 'center' }}>
          {!!parent && <IconButton onPress={back} icon={ChevronLeft}
            label={parent === 'chatInfo' ? groups.chatInfo : parent === 'settings' ? ru.backSettings : titles[parent]} />}
          <Text accessibilityRole="header" style={{ flex: 1, fontSize: 20, color: colors.text, fontWeight: '600' }}>
            {title}
          </Text>
          <IconButton onPress={close} icon={X} label={ru.close} />
        </View>
        <ScrollView key={key} ref={scroll} keyboardShouldPersistTaps="handled"
          keyboardDismissMode={dialog === 'factors' && Platform.OS === 'ios' ? 'interactive' : undefined}
          style={{ flexGrow: 0, marginHorizontal: -4 }} contentContainerStyle={{ paddingHorizontal: 4 }}>
          {dialog === 'write' ? <Lookup select={select} />
            : dialog === 'devices' ? <Devices sessionId={session.session_id} />
            : dialog === 'factors' ? <SecuritySettings scroll={scroll} />
            : dialog === 'recovery' ? <RecoverySettings />
            : dialog === 'emergency' ? <Emergency />
            : dialog === 'notifications' ? <NotificationSettings />
            : dialog === 'journal' ? <SecurityJournal />
            : dialog === 'settings' ? <Preferences />
            : dialog === 'createGroup' ? <GroupEditor select={select} />
            : dialog === 'incoming' ? <Incoming select={select} />
            : dialog === 'blocked' ? <Blocked />
            : typeof dialog === 'object' && 'eventId' in dialog ? <SecurityDetail eventId={dialog.eventId} />
            : !chat ? null
            : message ? <MessageMenu chat={chat} messageId={dialog.messageId} />
            : restricted ? <Note>{groups.noRights}</Note>
            : dialog === 'invite' ? <Lookup select={select} inviteTo={chat} />
            : dialog === 'editGroup' ? <GroupEditor select={select} chat={chat} />
            : member ? <Roster chat={chat} selected={dialog.memberId} />
            : <ChatInfo chat={chat} />}
        </ScrollView>
      </View>
    </KeyboardAvoidingView>
    {hidden && <View accessibilityViewIsModal style={{ position: 'absolute', inset: 0, backgroundColor: colors.canvas }} />}
  </Modal>
}
