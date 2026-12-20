import { ChevronLeft, X } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { AppState, Platform, ScrollView, View, type ScrollViewInstance } from 'react-native'
import { AppText, IconButton } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { Menu, Panel } from '../../ui/platform'
import { ru } from '../../ui/strings'
import { Emergency } from '../approvals/Emergency'
import { ChatContext, useChats, useSelectChat, type ChatDialog, type ChatPanel } from '../chatContext'
import { chatForActions } from '../conversationList'
import { Devices } from '../devices'
import { SecuritySettings } from '../factors'
import { ChatInfo, Roster } from '../groups/ChatInfo'
import { Note } from '../groups/controls'
import { Blocked, GroupEditor, Incoming } from '../groups/Manage'
import { groups } from '../groups/strings'
import { Viewer } from '../media/Attachment'
import { NotificationSettings } from '../notifications'
import { RecoverySettings } from '../recovery'
import { SecurityDetail, SecurityJournal } from '../security'
import { MessageMenu } from '../thread/MessageMenu'
import { strings as messages } from '../thread/strings'
import { Lookup } from './Lookup'
import { Preferences } from './Profile'

const titles = { ...ru, ...groups }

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
  return <Menu hidden={hidden} onBack={back} onClose={close}>
    <Panel style={{ maxWidth: parent || dialog === 'chatInfo' ? 460 : 400, maxHeight: '90%',
      width: '100%', padding: space.xl, gap: space.md }}>
      <View style={{ flexDirection: 'row', alignItems: 'center' }}>
        {!!parent && <IconButton onPress={back} icon={ChevronLeft} symbol="chevron.backward"
          label={parent === 'chatInfo' ? groups.chatInfo : parent === 'settings' ? ru.backSettings : titles[parent]} />}
        <AppText variant="title" accessibilityRole="header" style={{ flex: 1 }}>{title}</AppText>
        <IconButton onPress={close} icon={X} symbol="xmark" label={ru.close} />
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
    </Panel>
  </Menu>
}
