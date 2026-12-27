import { Ban, Bell, ChevronRight, HardDrive, KeyRound, LifeBuoy, MonitorSmartphone, Moon, ShieldAlert,
  ShieldCheck, UserPlus, UserRound } from 'lucide-react-native'
import { useContext, type ReactNode } from 'react'
import { Pressable, View } from 'react-native'
import { isIOS, isIPad } from '../../platform/apple'
import { Local } from '../offline/Local'
import { Avatar } from '../../ui/Avatar'
import { AppText, ListRow } from '../../ui/controls'
import { layout, space } from '../../ui/metrics'
import { SymbolIcon } from '../../ui/platform'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { ThemeSwitch } from '../../ui/ThemeSwitch'
import { Section } from '../groups/controls'
import { groups } from '../groups/strings'
import { SettingsGroup } from './Group'

type LocalPage = 'appearance' | 'storage'

const accountRows = [
  { page: 'factors', label: ru.factors, subtitle: 'Пароль, TOTP и ключи доступа', icon: KeyRound, symbol: 'lock.shield' },
  { page: 'devices', label: ru.devices, icon: MonitorSmartphone, symbol: 'desktopcomputer' },
  { page: 'recovery', label: ru.recovery, icon: LifeBuoy, symbol: 'lifepreserver' },
  { page: 'journal', label: ru.journal, icon: ShieldCheck, symbol: 'clock.arrow.circlepath' },
  { page: 'blocked', label: groups.blocked, icon: Ban, symbol: 'nosign' },
] as const

type Account = {
  avatar: ReactNode
  name: string
  username: string
  busy: boolean
  serviceInvites: boolean
  open(page: 'profile' | 'notifications' | 'emergency' | 'serviceInvites' | typeof accountRows[number]['page']): void
}

function Placeholder({ size }: { size: number }) {
  const { colors } = useTheme()
  const local = useContext(Local)
  const revision = local?.snapshot.list.own_avatar_id
  if (local && revision) return <Avatar local name={ru.profile} size={size}
    accountId={local.owner.accountId} revision={revision} />
  return <View aria-hidden style={{ width: size, height: size, borderRadius: size / 2,
    alignItems: 'center', justifyContent: 'center', backgroundColor: colors.sent }}>
    <SymbolIcon icon={UserRound} symbol="person.fill" size={size / 2} color={colors.secondary} />
  </View>
}

export function SettingsButton({ onPress, children }: { onPress: () => void; children?: ReactNode }) {
  const { colors } = useTheme()
  return <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel={ru.settings}
    {...(!isIOS && { dataSet: { sc: 'icon' } })}
    style={({ pressed }) => [layout.icon, isIPad && { cursor: 'pointer' }, pressed && { backgroundColor: colors.accent }]}>
    {children ?? <Placeholder size={38} />}
  </Pressable>
}

export function AppearanceSettings() {
  return <SettingsGroup title="Тема приложения"><ThemeSwitch expanded /></SettingsGroup>
}

// The read-only shell supplies only local navigation. Neither the profile nor
// account actions are fetched or inferred from the current transport session.
export function PreferenceList({ account, open, exit, error, saved }: {
  account?: Account
  open: (page: LocalPage) => void
  saved?: ReactNode
  exit: ReactNode
  error?: ReactNode
}) {
  const { colors, mode } = useTheme()
  const disabled = !account || account.busy
  const name = account?.name ?? ru.profile
  const subtitle = account ? '@' + account.username : 'Доступен при подключении'
  return <View style={{ gap: space.xxl }}>
    <Section>
      <Pressable accessibilityRole="button" accessibilityLabel={ru.profile}
        accessibilityValue={{ text: account ? name + ', ' + subtitle : subtitle }}
        disabled={disabled} onPress={() => account?.open('profile')}
        style={({ pressed }) => [layout.row, { padding: space.md, borderRadius: 16,
          backgroundColor: pressed ? colors.pressed : colors.surface }]}>
        {account?.avatar ?? <Placeholder size={64} />}
        <View style={{ flex: 1, gap: space.xs }}>
          <AppText variant="title">{name}</AppText>
          <AppText tone="secondary">{subtitle}</AppText>
        </View>
        <SymbolIcon icon={ChevronRight} symbol="chevron.forward" color={colors.secondary} size={17} />
      </Pressable>
    </Section>
    <SettingsGroup>
      {saved}
      <ListRow label={ru.theme} icon={Moon} symbol="circle.lefthalf.filled" value={ru[mode]}
        disabled={account?.busy} disclosure onPress={() => open('appearance')} />
      {isIOS && <ListRow label={ru.storage} icon={HardDrive} symbol="internaldrive" disabled={account?.busy}
        disclosure onPress={() => open('storage')} />}
      <ListRow label={ru.notifications} icon={Bell} symbol="bell" disabled={disabled} disclosure
        onPress={() => account?.open('notifications')} />
    </SettingsGroup>
    <SettingsGroup title="Аккаунт">
      {account?.serviceInvites && <ListRow label={ru.serviceInvites} icon={UserPlus} symbol="person.badge.plus"
        disabled={disabled} disclosure onPress={() => account.open('serviceInvites')} />}
      {accountRows.map(({ page, ...props }) => <ListRow key={page} {...props}
        disabled={disabled} disclosure onPress={() => account?.open(page)} />)}
    </SettingsGroup>
    <SettingsGroup>
      <ListRow label={ru.emergency} icon={ShieldAlert} symbol="exclamationmark.shield" danger disclosure
        disabled={disabled} onPress={() => account?.open('emergency')} />
      {exit}
    </SettingsGroup>
    {error}
  </View>
}
