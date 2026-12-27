import { CallSettings } from '../calls'
import { type ReactNode } from 'react'
import { View } from 'react-native'
import { ShieldCheck } from 'lucide-react-native'
import { useChats } from '../chatContext'
import { Label, Note, Option } from '../groups/controls'

export function NotificationProvider({ children }: { children: ReactNode }) {
  return children
}

export function useNotificationRecovery() {
  return undefined
}

export function NotificationSettings() {
  const { show } = useChats()
  return <View style={{ gap: 12 }}>
    <Label>В открытом приложении</Label>
    <Note>Новые сообщения появятся в списке чатов. Чтобы отключить оповещения в отдельном чате, откройте сведения о нём.</Note>
    <Note>Важные события безопасности всегда доступны в SimpleChat Security. Фоновые уведомления доступны на iOS.</Note>
    <Option icon={ShieldCheck} label="Журнал безопасности" onPress={() => show('journal')} />
    <CallSettings />
  </View>
}
