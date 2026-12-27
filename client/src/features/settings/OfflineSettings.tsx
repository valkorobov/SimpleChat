import { LogOut } from 'lucide-react-native'
import { useEffect, useState } from 'react'
import { AppState } from 'react-native'
import { isIPad } from '../../platform/apple'
import { ListRow } from '../../ui/controls'
import { PhoneSheet } from '../../ui/Sheet'
import { ru } from '../../ui/strings'
import type { LocalPanel } from '../chatContext'
import { local } from '../offline/content'
import type { LocalAccess } from '../offline/Local'
import { DataStorage } from './DataStorage'
import { AppearanceSettings, PreferenceList } from './PreferenceList'

type Open = (page: LocalPanel) => void

export function OfflinePreferences({ open, onForget }: { open: Open; onForget?: () => void }) {
  return <PreferenceList open={open}
    exit={<ListRow testID="offline-forget" label={local.forget} icon={LogOut}
      symbol="rectangle.portrait.and.arrow.right" danger disabled={!onForget} onPress={() => onForget?.()} />} />
}

export function OfflineSettings({ page, open, access }: {
  page: NonNullable<LocalPanel>; open: Open; access?: LocalAccess
}) {
  const [hidden, setHidden] = useState(AppState.currentState !== 'active')
  useEffect(() => {
    const subscription = AppState.addEventListener('change', state => setHidden(state !== 'active'))
    return () => subscription.remove()
  }, [])

  const pages = isIPad ? [{ key: 'settings', title: ru.settings,
    content: <OfflinePreferences open={open} onForget={access?.onForget} /> }] : []
  if (page === 'appearance') pages.push({ key: page, title: ru.theme, content: <AppearanceSettings /> })
  if (page === 'storage' && access) pages.push({ key: page, title: ru.storage, content: <DataStorage onCleared={access.onCleared} /> })
  return <PhoneSheet size="large" hidden={hidden} pages={pages}
    visible={!!access} onDismiss={() => open(null)}
    close={() => open(null)} back={() => open(isIPad && page !== 'settings' ? 'settings' : null)} />
}
