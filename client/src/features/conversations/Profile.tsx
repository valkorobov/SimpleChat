import { Ban, Bell, KeyRound, LogOut, MonitorSmartphone, ShieldCheck } from 'lucide-react-native'
import { useState } from 'react'
import { Pressable, View } from 'react-native'
import { api } from '../../api/transport'
import { isIPhone } from '../../platform/iphone'
import { Avatar } from '../../ui/Avatar'
import { AppText, ListRow, Notice, Separator } from '../../ui/controls'
import { layout, space } from '../../ui/metrics'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { ThemeSwitch } from '../../ui/ThemeSwitch'
import { useChats } from '../chatContext'
import { groups } from '../groups/strings'
import { AvatarEditor } from '../media/Picker'

export function ProfileButton() {
  const { colors } = useTheme()
  const { session: { profile }, show, avatar } = useChats()
  return <Pressable onPress={() => show('settings')} accessibilityRole="button"
    accessibilityLabel={isIPhone ? ru.settings : undefined}
    style={({ pressed }) => isIPhone ? [layout.icon, pressed && { opacity: 0.65 }] : [layout.row, {
      padding: space.lg, borderTopWidth: 1, borderColor: colors.divider,
      backgroundColor: pressed ? colors.pressed : colors.surface,
    }]}>
    <Avatar name={profile.display_name} size={isIPhone ? 38 : 40} accountId={profile.account_id} revision={avatar} />
    {!isIPhone && <View style={{ flex: 1 }}>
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

export function Preferences() {
  const { session: { profile }, show, avatar } = useChats()
  const [error, setError] = useState(false)
  const [busy, setBusy] = useState(false)
  async function logout() {
    setBusy(true)
    try { await api.logout() }
    catch { setError(true); setBusy(false) }
  }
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
