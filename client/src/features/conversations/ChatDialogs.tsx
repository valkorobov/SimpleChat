import { ChevronLeft, X } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { AppState, Platform, ScrollView, View, type ScrollViewInstance } from 'react-native'
import { isIOS } from '../../platform/apple'
import { Avatar } from '../../ui/Avatar'
import { PhoneSheet } from '../../ui/Sheet'
import { AppText, IconButton } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { Menu, Panel } from '../../ui/platform'
import type { MenuAnchor } from '../../ui/platformTypes'
import { ru } from '../../ui/strings'
import { Emergency } from '../approvals/Emergency'
import { ChatContext, useChats, useSelectChat, type ChatDialog, type ChatPanel } from '../chatContext'
import { chatForActions } from '../conversationList'
import { Devices } from '../devices'
import { SecuritySettings } from '../factors'
import { ChatInfo, Roster } from '../groups/ChatInfo'
import { Blocked, GroupEditor, Incoming } from '../groups/Manage'
import { groups } from '../groups/strings'
import { Viewer } from '../media/Viewer'
import { NotificationSettings } from '../notifications'
import { RecoverySettings } from '../recovery'
import { SecurityDetail, SecurityJournal } from '../security'
import { isSettingsPanel, pageKey } from '../settings/pages'
import { PhoneSettings } from '../settings/PhoneSettings'
import { MessageMenu } from '../thread/MessageMenu'
import { strings as messages } from '../thread/strings'
import { Lookup } from './Lookup'
import { Preferences } from './Profile'

const titles = { ...ru, ...groups }

export function ChatDialogHost() {
  const { dialog } = useChats()
  return dialog && typeof dialog === 'object' && 'rowMembershipId' in dialog
    ? <RowDialog key={dialog.rowMembershipId} membershipId={dialog.rowMembershipId} origin={dialog.anchor} />
    : <DialogContent dialog={dialog} />
}

// Scope the existing info screen and its submenus to the pressed row. The open
// thread and its unread cursor stay untouched even in the two-column layout.
function RowDialog({ membershipId, origin }: { membershipId: string; origin?: MenuAnchor }) {
  const state = useChats()
  const [dialog, setDialog] = useState<ChatPanel>('chatInfo')
  const [anchor, setAnchor] = useState(origin)
  const chat = chatForActions(state.chats, membershipId)
  const { show } = state
  useEffect(() => { if (!chat) show(null) }, [chat, show])
  if (!chat) return null
  const navigate = (next: ChatDialog) => {
    if (!next || (typeof next === 'object' && 'rowMembershipId' in next)) show(next)
    else { setAnchor(undefined); setDialog(next) }
  }
  return <ChatContext.Provider value={{ ...state, chat, dialog, show: navigate }}>
    <DialogContent dialog={dialog} rowAnchor={anchor} />
  </ChatContext.Provider>
}

function DialogContent({ dialog, rowAnchor }: { dialog: ChatPanel; rowAnchor?: MenuAnchor }) {
  const { show, session, chat, wide, listWidth } = useChats()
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
  const member = !!dialog && typeof dialog === 'object' && 'memberId' in dialog
  const editingGroup = dialog === 'invite' || dialog === 'editGroup' || member
  const restricted = editingGroup && (chat?.kind !== 'group' || chat.role === 'member')
  useEffect(() => { if (restricted) show(chat ? 'chatInfo' : null) }, [restricted, chat, show])
  if (!dialog) return null
  if (isIOS && isSettingsPanel(dialog)) {
    return <PhoneSettings key={pageKey(dialog)} start={dialog} hidden={hidden} />
  }
  if (typeof dialog === 'object' && 'attachmentId' in dialog) return <Viewer id={dialog.attachmentId} hidden={hidden} />
  const close = () => show(null)
  const message = typeof dialog === 'object' && 'messageId' in dialog
  const anchor = message ? dialog.anchor : rowAnchor
  const parent = dialog === 'recovery' || dialog === 'emergency' ? 'factors'
    : dialog === 'devices' || dialog === 'journal' || dialog === 'blocked' || dialog === 'factors' || dialog === 'notifications' ? 'settings'
    : dialog === 'createGroup' ? 'write'
    : editingGroup ? 'chatInfo' : null
  const title = typeof dialog === 'object' ? member ? groups.member : message
    ? dialog.mode === 'edit' ? messages.edit : dialog.mode === 'delete' ? messages.deleteForAll : messages.menu
    : ru.event : titles[dialog]
  const key = typeof dialog !== 'object' ? dialog : member ? dialog.memberId
    : message ? dialog.messageId + (dialog.mode ?? '') : String(dialog.eventId)
  const back = () => show(parent)
  const content = dialog === 'write' ? <Lookup select={select} />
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
    : !chat || restricted ? null
    : message ? <MessageMenu chat={chat} messageId={dialog.messageId} mode={dialog.mode} />
    : dialog === 'invite' ? <Lookup select={select} inviteTo={chat} />
    : dialog === 'editGroup' ? <GroupEditor select={select} chat={chat} />
    : member ? <Roster chat={chat} selected={dialog.memberId} mode={dialog.mode} />
    : <ChatInfo chat={chat} quick={!!rowAnchor} />

  if (isIOS && (dialog === 'write' || dialog === 'createGroup' || dialog === 'incoming' ||
    dialog === 'chatInfo' || editingGroup || message)) {
    const pages = []
    // Keep the search, roster and scroll position alive under the pushed editor.
    if (parent === 'write') pages.push({ key: parent, title: ru.write, content: <Lookup select={select} /> })
    if (parent === 'chatInfo' && chat) pages.push({ key: parent, title: groups.chatInfo, content: <ChatInfo chat={chat} /> })
    pages.push({ key, title, content })
    const large = editingGroup || dialog === 'createGroup' || dialog === 'chatInfo' || (message && dialog.mode === 'edit')
    return <PhoneSheet size={large ? 'large' : 'medium'} hidden={hidden} back={back} close={close} pages={pages} />
  }
  const web = Platform.OS === 'web'
  const inset = !anchor && wide && (dialog === 'chatInfo' || editingGroup || message) ? listWidth : 0
  return <Menu hidden={hidden} onBack={back} onClose={close} title={rowAnchor ? ru.chatActions : title}
    page={key} anchor={anchor} detailInset={inset}>
    <Panel style={web ? { width: '100%', flexShrink: 1, padding: space.sm, gap: space.xs }
      : { maxWidth: parent || dialog === 'chatInfo' ? 460 : 400, maxHeight: '90%',
        width: '100%', padding: space.xl, gap: space.md }}>
      <View {...(web && { dataSet: { sc: 'dialog-header' } })}
        style={{ flexDirection: 'row', alignItems: 'center', gap: web ? space.sm : 0,
          paddingLeft: web && !parent ? space.sm : 0 }}>
        {!!parent && <IconButton onPress={back} icon={ChevronLeft} symbol="chevron.backward"
          label={parent === 'chatInfo' ? groups.chatInfo : parent === 'settings' ? ru.backSettings : titles[parent]} />}
        {rowAnchor && chat && <Avatar name={chat.title} size={36} chat={chat} />}
        <AppText variant={anchor ? 'headline' : 'title'} accessibilityRole="header"
          numberOfLines={rowAnchor ? 1 : undefined} style={{ flex: 1 }}>
          {rowAnchor && chat ? chat.title : title}
        </AppText>
        <IconButton onPress={close} icon={X} symbol="xmark" label={ru.close} />
      </View>
      <ScrollView key={key} ref={scroll} keyboardShouldPersistTaps="handled"
        keyboardDismissMode={dialog === 'factors' && Platform.OS === 'ios' ? 'interactive' : undefined}
        style={{ flexGrow: 0, marginHorizontal: web ? 0 : -4 }}
        contentContainerStyle={web ? { padding: anchor ? space.xs : space.md } : { paddingHorizontal: 4 }}>
        {content}
      </ScrollView>
    </Panel>
  </Menu>
}
