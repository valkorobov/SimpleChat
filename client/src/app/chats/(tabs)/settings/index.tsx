import { ScrollView } from 'react-native'
import { useChats } from '../../../../features/chatContext'
import { Preferences } from '../../../../features/conversations/Profile'
import { space } from '../../../../ui/metrics'

export default function Settings() {
  const { show } = useChats()
  return <ScrollView contentInsetAdjustmentBehavior="automatic"
    contentContainerStyle={{ padding: space.lg, paddingBottom: space.xxl }}>
    <Preferences open={show} />
  </ScrollView>
}
