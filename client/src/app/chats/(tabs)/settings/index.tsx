import { ScrollView } from 'react-native'
import { OfflinePreferences } from '../../../../features/settings/OfflineSettings'
import { useChatPane } from '../../../../features/chatContext'
import { Preferences } from '../../../../features/conversations/Profile'
import { space } from '../../../../ui/metrics'
import { useSharingScreen } from '../../../../features/calls'

export default function Settings() {
  const pane = useChatPane()
  const sharing = useSharingScreen()
  if (sharing) return null
  return <ScrollView contentInsetAdjustmentBehavior="automatic"
    contentContainerStyle={{ padding: space.lg, paddingBottom: space.xxl }}>
    {'local' in pane ? <OfflinePreferences open={pane.show} onForget={pane.local.onForget} /> : <Preferences open={pane.show} />}
  </ScrollView>
}
