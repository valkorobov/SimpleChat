import { useCallback, useState, type ComponentProps } from 'react'
import { isIPad } from '../../platform/apple'
import { PhoneSheet } from '../../ui/Sheet'
import { ru } from '../../ui/strings'
import { Emergency } from '../approvals/Emergency'
import { ChatContext, useChats, type ChatDialog } from '../chatContext'
import { PersonalProfile, Preferences } from '../conversations/Profile'
import { Devices } from '../devices'
import { SecuritySettings } from '../factors'
import { Blocked } from '../groups/Manage'
import { NotificationSettings } from '../notifications'
import { ServiceInvites } from '../serviceInvites'
import { RecoverySettings } from '../recovery'
import { SecurityDetail, SecurityJournal } from '../security'
import { DataStorage } from './DataStorage'
import { AppearanceSettings } from './PreferenceList'
import { isSettingsPanel, openPage, pageKey, type SettingsPage, type SettingsPanel } from './pages'

const titles = {
  ...ru, appearance: ru.theme, loginKeys: 'Ключи доступа', trusted: 'Доверенные устройства',
  blocked: 'Заблокированные', recovery: 'Восстановление', journal: 'Журнал',
}

export function PhoneSettings({ start, hidden }: { start: SettingsPanel; hidden: boolean }) {
  const state = useChats()
  const { show } = state
  const [stack, setStack] = useState<SettingsPage[]>(() =>
    isIPad && (start === 'storage' || start === 'appearance') ? ['settings', start] : [start])
  const open = useCallback((page: SettingsPage) => setStack(previous => openPage(previous, page)), [])
  const navigate = useCallback((panel: ChatDialog) => {
    if (isSettingsPanel(panel)) open(panel)
    else show(panel)
  }, [open, show])
  const close = () => show(null)
  const back = () => stack.length > 1 ? setStack(previous => previous.slice(0, -1)) : close()

  return <ChatContext.Provider value={{ ...state, show: navigate }}>
    <PhoneSheet size="large" hidden={hidden} close={close} back={back} pages={stack.map(page => ({
      key: pageKey(page), title: typeof page === 'string' ? titles[page] : ru.event, content: <SettingsContent page={page} open={open} inJournal={stack.includes('journal')} />,
    }))} />
  </ChatContext.Provider>
}

// Both presentations use the same screens. The native stack can additionally
// push a profile, theme or credential editor while retaining the previous page.
export function SettingsContent({ page, open, inJournal, scroll }: {
  page: SettingsPage
  open?: (page: SettingsPage) => void
  inJournal?: boolean
  scroll?: ComponentProps<typeof SecuritySettings>['scroll']
}) {
  const { session } = useChats()
  const confirmDevice = open && (() => open('trusted'))
  if (typeof page === 'object') return <SecurityDetail eventId={page.eventId} inJournal={inJournal} />
  switch (page) {
    case 'settings': return <Preferences open={open} />
    case 'profile': return <PersonalProfile />
    case 'appearance': return <AppearanceSettings />
    case 'storage': return <DataStorage />
    case 'devices': return <Devices sessionId={session.session_id} confirmDevice={confirmDevice} />
    case 'factors': return <SecuritySettings scroll={scroll} open={open} />
    case 'loginKeys':
    case 'trusted': return <SecuritySettings section={page} open={open} />
    case 'recovery': return <RecoverySettings />
    case 'emergency': return <Emergency confirmDevice={confirmDevice} />
    case 'notifications': return <NotificationSettings />
    case 'serviceInvites': return <ServiceInvites />
    case 'journal': return <SecurityJournal />
    case 'blocked': return <Blocked />
  }
}
