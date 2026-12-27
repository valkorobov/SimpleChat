import Constants from 'expo-constants'
import { Redirect, usePathname, useRouter } from 'expo-router'
import { useContext } from 'react'
import { Platform, View } from 'react-native'
import { Local } from '../features/offline/Local'
import { credentials } from '../platform/credentials'
import { profilePath } from '../platform/profilePath'
import { Action, Notice } from '../ui/controls'
import { ru } from '../ui/strings'
import Index from './index'

// Gate mounts routes only after sign-in or a local unlock. Verify the selected
// server again here because the user can change it during sign-in on iOS.
export default function ProfileLink() {
  const path = usePathname()
  const router = useRouter()
  const local = useContext(Local)
  const name = profilePath(Platform.OS === 'web' ? window.location.pathname : path)
  if (!name) return <Index />
  if (local) return <View style={{ flex: 1, justifyContent: 'center', padding: 24, gap: 16 }}>
    <Notice text={ru.profileOffline} />
    <Action label={ru.tryAgain} onPress={local.retry} />
    <Action label={ru.back} onPress={() => router.replace('/chats')} />
  </View>
  if (Platform.OS !== 'web' && credentials.origin() !== Constants.expoConfig?.extra?.passkeyOrigin) return <Index />
  return <Redirect href={{ pathname: '/chats', params: { profile: name } }} />
}
