import { Ban, Bell, KeyRound, LogOut, MonitorSmartphone, ShieldCheck } from 'lucide-react-native'
import { useState } from 'react'
import { View } from 'react-native'
import { api } from '../../api/transport'
import { isIOS } from '../../platform/apple'
import { Avatar } from '../../ui/Avatar'
import { AppText, ListRow, Notice, Separator } from '../../ui/controls'
import { layout, space } from '../../ui/metrics'
import { ru } from '../../ui/strings'
import { ThemeSwitch } from '../../ui/ThemeSwitch'
import { useChats } from '../chatContext'
import { groups } from '../groups/strings'
import { Option } from '../groups/controls'
import { AvatarEditor } from '../media/Picker'
import { useNotificationRecovery } from '../notifications'
import { SettingsGroup } from '../settings/Group'
import { PreferenceList, SettingsButton } from '../settings/PreferenceList'

export function ProfileButton() {
  const { session: { profile }, show, avatar } = useChats()
  return <SettingsButton onPress={() => show('settings')}>
    <Avatar name={profile.display_name} size={isIOS ? 38 : 40} accountId={profile.account_id} revision={avatar} />
  </SettingsButton>
}

const titles = { ...ru, ...groups }
const sections = [
  { key: 'factors', icon: KeyRound, symbol: 'key' },
  { key: 'notifications', icon: Bell, symbol: 'bell' },
  { key: 'devices', icon: MonitorSmartphone, symbol: 'desktopcomputer' },
  { key: 'journal', icon: ShieldCheck, symbol: 'checkmark.shield' },
  { key: 'blocked', icon: Ban, symbol: 'nosign' },
] as const

export function PersonalProfile() {
  const { session: { profile }, avatar } = useChats()
  return <View style={{ gap: space.xxl }}>
    <View style={{ alignItems: 'center', gap: space.sm }}>
      <Avatar name={profile.display_name} size={104} accountId={profile.account_id} revision={avatar} />
      <AppText accessibilityRole="header" variant="title" style={{ textAlign: 'center' }}>{profile.display_name}</AppText>
      <AppText tone="secondary" style={{ textAlign: 'center' }}>@{profile.username}</AppText>
    </View>
    <SettingsGroup note="Аватар и публичное имя видны собеседникам. Логин остаётся личным.">
      <AvatarEditor />
    </SettingsGroup>
  </View>
}

export function Preferences({ open }: { open?: (page: 'profile' | 'appearance') => void }) {
  const { session: { profile }, show, avatar } = useChats()
  const restoreNotifications = useNotificationRecovery()
  const [error, setError] = useState(false)
  const [busy, setBusy] = useState(false)
  async function logout() {
    setBusy(true)
    try { await api.logout() }
    catch { restoreNotifications?.(); setError(true); setBusy(false) }
  }
  if (open) return <PreferenceList
    account={{
      name: profile.display_name, username: profile.username, busy,
      avatar: <Avatar name={profile.display_name} size={64} accountId={profile.account_id} revision={avatar} />,
      open: page => page === 'profile' ? open(page) : show(page),
    }}
    open={page => page === 'appearance' ? open(page) : show(page)}
    exit={<Option label={ru.logout} icon={LogOut} symbol="rectangle.portrait.and.arrow.right" danger disabled={busy}
      confirmation="Вы выйдете из аккаунта на этом устройстве. Для доступа к чатам понадобится новый вход."
      confirmLabel="Выйти" onPress={logout} />}
    error={error && <Notice text={ru.logoutFailed} />}
  />
  return <View style={{ gap: space.lg }}>
    <View style={layout.row}>
      <Avatar name={profile.display_name} size={56} accountId={profile.account_id} revision={avatar} />
      <View style={{ flex: 1 }}>
        <AppText variant="headline">{profile.display_name}</AppText>
        <AppText variant="callout" tone="secondary">@{profile.username}</AppText>
      </View>
    </View>
    <AvatarEditor />
    <AppText variant="callout" tone="secondary" accessibilityRole="header">{ru.theme}</AppText>
    <ThemeSwitch expanded />
    <Separator />
    <View>
      {sections.map(({ key, icon, symbol }) => <ListRow key={key} label={titles[key]} icon={icon} symbol={symbol}
        subtitle={key === 'factors' ? 'TOTP, Passkey и пароль' : undefined}
        disclosure disabled={busy} onPress={() => show(key)} />)}
    </View>
    <Separator />
    {error && <Notice text={ru.logoutFailed} />}
    <ListRow label={ru.logout} icon={LogOut} symbol="rectangle.portrait.and.arrow.right" danger busy={busy} onPress={logout} />
  </View>
}
