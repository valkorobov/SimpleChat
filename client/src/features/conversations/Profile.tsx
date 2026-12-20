import { Ban, Bell, ChevronRight, KeyRound, LifeBuoy, LogOut, MonitorSmartphone, Moon, ShieldAlert, ShieldCheck } from 'lucide-react-native'
import { useState } from 'react'
import { Pressable, View } from 'react-native'
import { api } from '../../api/transport'
import { isIOS, isIPad } from '../../platform/apple'
import { Avatar } from '../../ui/Avatar'
import { AppText, ListRow, Notice, Separator } from '../../ui/controls'
import { layout, space } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { ThemeSwitch } from '../../ui/ThemeSwitch'
import { useChats } from '../chatContext'
import { groups } from '../groups/strings'
import { Option, Section } from '../groups/controls'
import { AvatarEditor } from '../media/Picker'
import { SettingsGroup } from '../settings/Group'

export function ProfileButton() {
  const { colors } = useTheme()
  const { session: { profile }, show, avatar } = useChats()
  return <Pressable onPress={() => show('settings')} accessibilityRole="button"
    accessibilityLabel={isIOS ? ru.settings : undefined}
    style={({ pressed }) => isIOS ? [layout.icon, isIPad && { cursor: 'pointer' }, pressed && { opacity: 0.65 }] : [layout.row, {
      padding: space.lg, borderTopWidth: 1, borderColor: colors.divider,
      backgroundColor: pressed ? colors.pressed : colors.surface,
    }]}>
    <Avatar name={profile.display_name} size={isIOS ? 38 : 40} accountId={profile.account_id} revision={avatar} />
    {!isIOS && <View style={{ flex: 1 }}>
      <AppText numberOfLines={1} variant="headline">{profile.display_name}</AppText>
      <AppText numberOfLines={1} variant="caption" tone="secondary">@{profile.username}</AppText>
    </View>}
  </Pressable>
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
  const { colors, mode } = useTheme()
  const [error, setError] = useState(false)
  const [busy, setBusy] = useState(false)
  async function logout() {
    setBusy(true)
    try { await api.logout() }
    catch { setError(true); setBusy(false) }
  }
  if (open) return <View style={{ gap: space.xxl }}>
    <Section>
      <Pressable accessibilityRole="button" accessibilityLabel="Профиль"
        accessibilityValue={{ text: profile.display_name + ', @' + profile.username }}
        disabled={busy} onPress={() => open('profile')}
        style={({ pressed }) => [layout.row, { padding: space.md, borderRadius: 16,
          backgroundColor: pressed ? colors.pressed : colors.surface }]}>
        <Avatar name={profile.display_name} size={64} accountId={profile.account_id} revision={avatar} />
        <View style={{ flex: 1, gap: space.xs }}>
          <AppText variant="title">{profile.display_name}</AppText>
          <AppText tone="secondary">@{profile.username}</AppText>
        </View>
        <SymbolIcon icon={ChevronRight} symbol="chevron.forward" color={colors.secondary} size={17} />
      </Pressable>
    </Section>
    <SettingsGroup>
      <ListRow label={ru.theme} icon={Moon} symbol="circle.lefthalf.filled" value={ru[mode]}
        disabled={busy} disclosure onPress={() => open('appearance')} />
      <ListRow label={ru.notifications} icon={Bell} symbol="bell" disabled={busy} disclosure onPress={() => show('notifications')} />
    </SettingsGroup>
    <SettingsGroup title="Аккаунт">
      <ListRow label={ru.factors} subtitle="Пароль, TOTP и ключи доступа" icon={KeyRound} symbol="lock.shield"
        disabled={busy} disclosure onPress={() => show('factors')} />
      <ListRow label={ru.devices} icon={MonitorSmartphone} symbol="desktopcomputer" disabled={busy} disclosure onPress={() => show('devices')} />
      <ListRow label={ru.recovery} icon={LifeBuoy} symbol="lifepreserver" disabled={busy} disclosure onPress={() => show('recovery')} />
      <ListRow label={ru.journal} icon={ShieldCheck} symbol="clock.arrow.circlepath" disabled={busy} disclosure onPress={() => show('journal')} />
      <ListRow label={groups.blocked} icon={Ban} symbol="nosign" disabled={busy} disclosure onPress={() => show('blocked')} />
    </SettingsGroup>
    <SettingsGroup>
      <ListRow label={ru.emergency} icon={ShieldAlert} symbol="exclamationmark.shield" danger disclosure
        disabled={busy} onPress={() => show('emergency')} />
      <Option label={ru.logout} icon={LogOut} symbol="rectangle.portrait.and.arrow.right" danger disabled={busy}
        confirmation="Вы выйдете из аккаунта на этом устройстве. Для доступа к чатам понадобится новый вход."
        confirmLabel="Выйти" onPress={logout} />
    </SettingsGroup>
    {error && <Notice text={ru.logoutFailed} />}
  </View>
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
