import { useRouter } from 'expo-router'
import { ChevronLeft, ChevronRight, LogOut, MessageCircle, MessageSquarePlus, MonitorSmartphone,
  Search, Settings, ShieldCheck, X } from 'lucide-react-native'
import { useEffect, useMemo, useRef, useState } from 'react'
import { ActivityIndicator, AppState, FlatList, KeyboardAvoidingView, Modal, Platform, Pressable,
  ScrollView, Text, TextInput, View } from 'react-native'
import { findProfile, type Chat, type Profile } from '../api/chat'
import { api, ApiError } from '../api/transport'
import { Avatar } from '../ui/Avatar'
import { Action, Center, IconButton } from '../ui/controls'
import { localTime, ru } from '../ui/strings'
import { ThemeSwitch } from '../ui/ThemeSwitch'
import { useTheme } from '../ui/theme'
import { useChats } from './chatContext'
import { withSecurity, type Conversation } from './conversationList'
import { Devices } from './devices'
import { SecurityDetail, SecurityJournal, SecurityRow, useSecurityPreview } from './security'

export { ChatContext, useChats, type ChatDialog } from './chatContext'

function Row({ item, select }: { item: Chat; select: (chat: Chat) => void }) {
  const { colors } = useTheme()
  const { chat, session } = useChats()
  const active = chat?.chat_id === item.chat_id
  const last = item.last_message
  return <Pressable onPress={() => select(item)}
    accessibilityRole="button" accessibilityState={{ selected: active }}
    style={({ pressed }) => ({
      flexDirection: 'row', alignItems: 'center', gap: 12, marginHorizontal: 8,
      borderRadius: 16, padding: 12, backgroundColor: active ? colors.sent : pressed ? colors.reaction : colors.surface,
    })}>
    <Avatar name={item.peer.display_name} size={48} />
    <View style={{ flex: 1, gap: 4 }}>
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8 }}>
        <Text numberOfLines={1} style={{ color: colors.text, fontSize: 16, fontWeight: '600', flex: 1 }}>
          {item.peer.display_name}
        </Text>
        {!!last && <Text style={{ color: colors.secondary, fontSize: 13 }}>{localTime(last.created_at)}</Text>}
      </View>
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8 }}>
        <Text numberOfLines={1} style={{ color: colors.secondary, fontSize: 15, lineHeight: 22, flex: 1 }}>
          {last?.sender_id === session.profile.account_id ? ru.you + ': ' : ''}
          {last ? last.text.replace(/\s+/g, ' ') : ru.noMessages}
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
  </Pressable>
}

function Lookup({ select }: { select: (chat: Chat) => void }) {
  const { colors } = useTheme()
  const { session, openDirect } = useChats()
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
      setError(status === 404 ? ru.missing : status === 429 ? ru.slowDown : ru.network)
    } finally {
      if (!controller.signal.aborted) setBusy(false)
    }
  }
  return <View style={{ gap: 16 }}>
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
      <Avatar name={peer.display_name} />
      <View style={{ flex: 1 }}>
        <Text style={{ color: colors.text, fontSize: 17, fontWeight: '600' }}>{peer.display_name}</Text>
        <Text style={{ color: colors.secondary, fontSize: 15 }}>@{peer.username}</Text>
      </View>
    </View>}
    {!!error && <Text accessibilityRole="alert" style={{ color: colors.danger, fontSize: 16 }}>{error}</Text>}
    <Action label={peer ? ru.open : ru.find} icon={peer ? MessageCircle : Search} onPress={submit}
      busy={busy} disabled={!name.trim()} />
  </View>
}

const sections = [
  { key: 'devices', icon: MonitorSmartphone },
  { key: 'journal', icon: ShieldCheck },
] as const

function Preferences() {
  const { colors } = useTheme()
  const { session: { profile }, show } = useChats()
  const [error, setError] = useState(false)
  const [busy, setBusy] = useState(false)
  async function logout() {
    setBusy(true)
    try { await api.logout() }
    catch { setError(true); setBusy(false) }
  }
  return <View style={{ gap: 16 }}>
    <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12 }}>
      <Avatar name={profile.display_name} size={56} />
      <View style={{ flex: 1 }}>
        <Text style={{ color: colors.text, fontWeight: '600', fontSize: 18 }}>{profile.display_name}</Text>
        <Text style={{ color: colors.secondary, fontSize: 15 }}>@{profile.username}</Text>
      </View>
    </View>
    <Text style={{ color: colors.secondary, fontSize: 15, fontWeight: '600', marginTop: 8 }}>{ru.theme}</Text>
    <ThemeSwitch expanded />
    <View style={{ borderTopColor: colors.divider, borderTopWidth: 1, paddingTop: 8 }}>
      {sections.map(({ key, icon: Icon }) => <Pressable key={key} accessibilityRole="button"
        accessibilityLabel={ru[key]} disabled={busy} onPress={() => show(key)}
        style={({ pressed }) => ({ flexDirection: 'row', alignItems: 'center', gap: 12, minHeight: 48,
          paddingHorizontal: 12, borderRadius: 12, backgroundColor: pressed ? colors.sent : colors.surface })}>
        <Icon size={20} color={colors.accent} />
        <Text style={{ color: colors.text, fontSize: 16, flex: 1 }}>{ru[key]}</Text>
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
  const { chat, securitySelected, wide, show } = useChats()
  return (item: Conversation) => {
    show(null)
    if (item.kind === 'system' ? securitySelected : item.chat_id === chat?.chat_id) return
    const path = '/chats/' + (item.kind === 'system' ? 'security' : item.chat_id)
    if (wide && (chat || securitySelected)) router.replace(path)
    else router.push(path)
  }
}

export function Chats() {
  const { colors } = useTheme()
  const { chats, session, loadingChats, chatsError, reloadChats, show } = useChats()
  const { latest } = useSecurityPreview()
  const rows = useMemo(() => withSecurity(chats, latest?.created_at), [chats, latest?.created_at])
  const select = useSelectChat()
  const write = () => show('write')
  return <View style={{ flex: 1, backgroundColor: colors.surface }}>
    <View style={{ flexDirection: 'row', alignItems: 'center', paddingHorizontal: 16, paddingVertical: 12,
      borderBottomColor: colors.divider, borderBottomWidth: 1 }}>
      <Text accessibilityRole="header" style={{ flex: 1, fontSize: 24, fontWeight: '700', color: colors.text }}>
        {ru.chats}
      </Text>
      <IconButton icon={Settings} onPress={() => show('settings')} label={ru.settings} />
      <IconButton icon={MessageSquarePlus} onPress={write} label={ru.write} />
    </View>
    {loadingChats ? <ActivityIndicator style={{ flex: 1 }} color={colors.accent} />
      : chatsError && !rows.length
      ? <Center text={chatsError} action={{ label: ru.tryAgain, onPress: reloadChats }} />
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
      <Avatar name={session.profile.display_name} size={40} />
      <View style={{ flex: 1 }}>
        <Text numberOfLines={1} style={{ color: colors.text, fontWeight: '600', fontSize: 16 }}>
          {session.profile.display_name}
        </Text>
        <Text numberOfLines={1} style={{ color: colors.secondary, fontSize: 13 }}>@{session.profile.username}</Text>
      </View>
    </Pressable>
  </View>
}

export function ChatDialogHost() {
  const { colors } = useTheme()
  const { dialog, show, session } = useChats()
  const select = useSelectChat()
  // A native modal is presented above SessionGate's privacy cover.
  const [hidden, setHidden] = useState(false)
  useEffect(() => {
    if (Platform.OS !== 'ios') return
    setHidden(AppState.currentState !== 'active')
    const subscription = AppState.addEventListener('change', state => setHidden(state !== 'active'))
    return () => subscription.remove()
  }, [])
  if (!dialog) return null
  const close = () => show(null)
  const section = dialog === 'devices' || dialog === 'journal'
  const back = () => show('settings')
  return <Modal visible transparent onRequestClose={section ? back : close}>
    <KeyboardAvoidingView behavior={Platform.OS === 'ios' ? 'padding' : undefined}
      style={{ flex: 1, justifyContent: 'center', alignItems: 'center', padding: 16 }}>
      <Pressable onPress={close} accessible={false} style={{ position: 'absolute', inset: 0,
        backgroundColor: 'rgba(7,24,17,0.42)' }} />
      <View accessibilityViewIsModal style={{ backgroundColor: colors.surface, maxWidth: section ? 460 : 400, maxHeight: '90%',
        borderRadius: 20, width: '100%', padding: 20, gap: 12 }}>
        <View style={{ flexDirection: 'row', alignItems: 'center' }}>
          {section && <IconButton onPress={back} icon={ChevronLeft} label={ru.backSettings} />}
          <Text accessibilityRole="header" style={{ flex: 1, fontSize: 20, color: colors.text, fontWeight: '600' }}>
            {typeof dialog === 'object' ? ru.event : ru[dialog]}
          </Text>
          <IconButton onPress={close} icon={X} label={ru.close} />
        </View>
        <ScrollView key={typeof dialog === 'object' ? dialog.eventId : dialog} keyboardShouldPersistTaps="handled"
          style={{ flexGrow: 0, marginHorizontal: -4 }} contentContainerStyle={{ paddingHorizontal: 4 }}>
          {dialog === 'write' ? <Lookup select={select} />
            : dialog === 'devices' ? <Devices sessionId={session.session_id} />
            : dialog === 'journal' ? <SecurityJournal />
            : typeof dialog === 'object' ? <SecurityDetail eventId={dialog.eventId} />
            : <Preferences />}
        </ScrollView>
      </View>
    </KeyboardAvoidingView>
    {hidden && <View accessibilityViewIsModal style={{ position: 'absolute', inset: 0, backgroundColor: colors.canvas }} />}
  </Modal>
}
