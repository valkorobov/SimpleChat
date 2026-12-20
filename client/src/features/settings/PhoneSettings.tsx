import { useCallback, useState } from 'react'
import { PhoneSheet } from '../../ui/Sheet'
import { ru } from '../../ui/strings'
import { ThemeSwitch } from '../../ui/ThemeSwitch'
import { Emergency } from '../approvals/Emergency'
import { ChatContext, useChats, type ChatDialog } from '../chatContext'
import { PersonalProfile, Preferences } from '../conversations/Profile'
import { Devices } from '../devices'
import { SecuritySettings } from '../factors'
import { Blocked } from '../groups/Manage'
import { NotificationSettings } from '../notifications'
import { RecoverySettings } from '../recovery'
import { SecurityDetail, SecurityJournal } from '../security'
import { SettingsGroup } from './Group'
import { isSettingsPanel, openPage, pageKey, type SettingsPage, type SettingsPanel } from './pages'

const titles = {
  ...ru, appearance: ru.theme, profile: 'Профиль', loginKeys: 'Ключи доступа', trusted: 'Доверенные устройства',
  blocked: 'Заблокированные', recovery: 'Восстановление', journal: 'Журнал',
}

export function PhoneSettings({ start, hidden }: { start: SettingsPanel; hidden: boolean }) {
  const state = useChats()
  const { show, session } = state
  const [stack, setStack] = useState<SettingsPage[]>([start])
  const open = useCallback((page: SettingsPage) => setStack(previous => openPage(previous, page)), [])
  const navigate = useCallback((panel: ChatDialog) => {
    if (isSettingsPanel(panel)) open(panel)
    else show(panel)
  }, [open, show])
  const close = () => show(null)
  const back = () => stack.length > 1 ? setStack(previous => previous.slice(0, -1)) : close()

  function render(page: SettingsPage) {
    if (typeof page === 'object') return <SecurityDetail eventId={page.eventId} inJournal={stack.includes('journal')} />
    switch (page) {
      case 'settings': return <Preferences open={open} />
      case 'profile': return <PersonalProfile />
      case 'appearance': return <SettingsGroup title="Тема приложения"><ThemeSwitch expanded /></SettingsGroup>
      case 'devices': return <Devices sessionId={session.session_id} confirmDevice={() => open('trusted')} />
      case 'factors': return <SecuritySettings open={open} />
      case 'loginKeys':
      case 'trusted': return <SecuritySettings section={page} open={open} />
      case 'recovery': return <RecoverySettings />
      case 'emergency': return <Emergency confirmDevice={() => open('trusted')} />
      case 'notifications': return <NotificationSettings />
      case 'journal': return <SecurityJournal />
      case 'blocked': return <Blocked />
    }
  }

  return <ChatContext.Provider value={{ ...state, show: navigate }}>
    <PhoneSheet size="large" hidden={hidden} close={close} back={back} pages={stack.map(page => ({
      key: pageKey(page), title: typeof page === 'string' ? titles[page] : ru.event, content: render(page),
    }))} />
  </ChatContext.Provider>
}
