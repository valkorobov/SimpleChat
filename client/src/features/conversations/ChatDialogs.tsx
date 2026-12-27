import { useEffect, useRef, useState } from 'react'
import { AppState, type ScrollViewInstance } from 'react-native'
import { isIOS } from '../../platform/apple'
import type { MenuAnchor } from '../../ui/platformTypes'
import { ru } from '../../ui/strings'
import { ChatContext, useChats, useSelectChat, type ChatDialog, type ChatPanel } from '../chatContext'
import { chatForActions } from '../conversationList'
import { ChatInfo, Roster } from '../groups/ChatInfo'
import { GroupEditor, Incoming } from '../groups/Manage'
import { groups } from '../groups/strings'
import { Viewer } from '../media/Viewer'
import { isSettingsPanel, pageKey } from '../settings/pages'
import { PhoneSettings, SettingsContent } from '../settings/PhoneSettings'
import { MessageMenu } from '../thread/MessageMenu'
import { strings as messages } from '../thread/strings'
import { DialogFrame } from './DialogFrame'
import { Lookup, ProfileById } from './Lookup'

const titles = { ...ru, ...groups, appearance: ru.theme }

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

function DialogContent({ dialog: panel, rowAnchor }: { dialog: ChatPanel; rowAnchor?: MenuAnchor }) {
  const { show, chat, wide, listWidth } = useChats()
  const lookup = !!panel && typeof panel === 'object' && 'lookup' in panel
  const byName = !!panel && typeof panel === 'object' && 'handle' in panel
  const byId = !!panel && typeof panel === 'object' && 'profileId' in panel
  const card = byName || byId
  const dialog = lookup || card ? 'write' : panel
  const select = useSelectChat()
  // A native modal is presented above SessionGate's privacy cover.
  const [hidden, setHidden] = useState(false)
  const scroll = useRef<ScrollViewInstance>(null)
  useEffect(() => {
    if (!isIOS) return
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
    : dialog === 'profile' || dialog === 'devices' || dialog === 'journal' || dialog === 'blocked' ||
      dialog === 'factors' || dialog === 'notifications' || dialog === 'serviceInvites' ? 'settings'
    : dialog === 'createGroup' ? 'write'
    : editingGroup ? 'chatInfo' : null
  const title = card ? ru.profile : typeof dialog === 'object' ? member ? groups.member : message
    ? dialog.mode === 'forward' ? 'Кому переслать' : dialog.mode === 'edit' ? messages.edit
      : dialog.mode === 'delete' ? (chat?.kind === 'saved' ? messages.deleteSaved : messages.deleteForAll) : messages.menu
    : ru.event : titles[dialog]
  const key = byId ? panel.profileId : byName ? '@' + panel.handle
    : typeof dialog !== 'object' ? dialog : member ? dialog.memberId
    : message ? dialog.messageId + (dialog.mode ?? '') : String(dialog.eventId)
  const back = () => show(parent)
  const content = byId ? <ProfileById key={key} select={select} id={panel.profileId} />
    : byName ? <Lookup key={key} select={select} initialName={panel.handle} link />
    : dialog === 'write' ? <Lookup select={select} initialName={lookup ? panel.lookup : undefined} />
    : isSettingsPanel(dialog) ? <SettingsContent page={dialog} scroll={scroll} />
    : dialog === 'createGroup' ? <GroupEditor select={select} />
    : dialog === 'incoming' ? <Incoming select={select} />
    : !chat || restricted ? null
    : message ? <MessageMenu chat={chat} messageId={dialog.messageId} mode={dialog.mode} />
    : dialog === 'invite' ? <Lookup select={select} inviteTo={chat} />
    : dialog === 'editGroup' ? <GroupEditor select={select} chat={chat} />
    : member ? <Roster chat={chat} selected={dialog.memberId} mode={dialog.mode} />
    : <ChatInfo chat={chat} quick={!!rowAnchor} />

  const pages = []
  // Keep the search, roster and scroll position alive under the pushed editor.
  if (isIOS && parent === 'write') pages.push({ key: parent, title: ru.write, content: <Lookup select={select} /> })
  if (isIOS && parent === 'chatInfo' && chat) pages.push({ key: parent, title: groups.chatInfo, content: <ChatInfo chat={chat} /> })
  pages.push({ key, title, content })
  const large = editingGroup || dialog === 'createGroup' || dialog === 'chatInfo' || (message && (dialog.mode === 'edit' || dialog.mode === 'forward'))
  const inset = !anchor && wide && (dialog === 'chatInfo' || editingGroup || message) ? listWidth : 0
  const backLabel = parent === 'chatInfo' ? groups.chatInfo : parent === 'settings' ? ru.backSettings
    : parent ? titles[parent] : undefined
  return <DialogFrame size={large ? 'large' : 'medium'} hidden={hidden} back={back} close={close} pages={pages}
    backLabel={backLabel} anchor={anchor} row={rowAnchor ? chat : undefined} detailInset={inset} scroll={scroll} />
}
