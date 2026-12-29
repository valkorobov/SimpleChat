// Test-only entry for expo export:embed. Runs in a disposable simulator
// against the isolated probe. Neither the microphone nor camera is opened.
import { registerRootComponent } from 'expo'
import { useEffect, useState } from 'react'
import { Text, View } from 'react-native'
import { MediaVideo, useRoomMedia } from '../../src/features/groupCalls/media'

const room = process.env.EXPO_PUBLIC_GROUP_PROBE_ROOM
const http = 'http://127.0.0.1:' + Number(process.env.EXPO_PUBLIC_GROUP_PROBE_PORT ?? 17887)
const url = 'ws://127.0.0.1:' + Number(process.env.EXPO_PUBLIC_GROUP_PROBE_SFU_PORT ?? 17880)

function GroupReceiver() {
  const [status, setStatus] = useState('Preparing')
  const [token, setToken] = useState('')
  const media = useRoomMedia(token ? { url, token, mic: false, camera: false } : null)
  useEffect(() => {
    if (!room || !/^sc-[0-9a-f-]{36}$/.test(room)) return setStatus('Missing probe room')
    void fetch(http + '/token', { method: 'POST', body: JSON.stringify({ room }) })
      .then(async res => {
        if (!res.ok) throw new Error()
        setToken((await res.json()).token)
      })
      .catch(() => setStatus('Probe unavailable'))
  }, [])
  const peers = media.participants.filter(p => !p.local)
  return <View style={{ flex: 1, backgroundColor: '#ffffff', paddingTop: 110, gap: 12 }}>
    <Text style={{ textAlign: 'center', fontSize: 20 }}>
      {token ? media.state : status} · {peers.length} remote · {peers.filter(p => p.mic).length} mics
    </Text>
    {peers.map(p => <MediaVideo key={p.identity} identity={p.identity}
      style={{ width: '100%', aspectRatio: 16 / 9 }}/>)}
  </View>
}

registerRootComponent(GroupReceiver)
