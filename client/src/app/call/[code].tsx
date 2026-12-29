import { useRouter } from 'expo-router'
import { useContext, useLayoutEffect } from 'react'
import { Platform, View } from 'react-native'
import { Local } from '../../features/offline/Local'
import { roomLink, roomLinks } from '../../platform/roomPath'
import { Action, Notice } from '../../ui/controls'

// iOS links are verified before routing. On Web never trust decoded route params.
// Move to /chats before rendering the preview, keeping the code only in memory.
export default function RoomRoute() {
  const local = useContext(Local)
  const router = useRouter()
  useLayoutEffect(() => {
    if (local) return
    if (Platform.OS === 'web') {
      roomLinks.set(roomLink(window.location.href, window.location.origin, true))
    }
    router.replace('/chats')
  }, [router, local])
  return local && <View style={{ flex: 1, justifyContent: 'center', padding: 24, gap: 16 }}>
    <Notice text="Для участия в звонке нужно подключение к интернету." />
    <Action label="Повторить" onPress={local.retry} />
    <Action label="К чатам" onPress={() => { roomLinks.set(); router.replace('/chats') }} />
  </View>
}
