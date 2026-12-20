import { useEffect, useState, type ReactNode } from 'react'
import { ActivityIndicator, Image, Text, View, type ImageStyle } from 'react-native'
import { api } from '../../api/transport'
import { useTheme } from '../../ui/theme'
import { media } from './strings'

// Keep private images scoped to the mounted row or viewer. A deleted message,
// revoked membership or replaced avatar immediately releases its local URL.
export function PrivateImage({ path, sessionId, style, fallback, cover }: {
  path: string; sessionId: string; style: ImageStyle; fallback?: ReactNode; cover?: boolean
}) {
  const { colors } = useTheme()
  const [url, setUrl] = useState<string>()
  useEffect(() => {
    const controller = new AbortController()
    let active: string | undefined
    setUrl(undefined)
    void api.request<Blob>(path, { sessionId, signal: controller.signal, binary: true }).then(blob => {
      if (controller.signal.aborted) return
      active = URL.createObjectURL(blob)
      setUrl(active)
    }).catch(() => { if (!controller.signal.aborted) setUrl('') })
    return () => {
      controller.abort()
      if (active) URL.revokeObjectURL(active)
    }
  }, [path, sessionId])
  if (url) return <Image style={style} source={{ uri: url }} resizeMode={cover ? 'cover' : 'contain'}
    onError={() => setUrl('')} />
  if (fallback) return fallback
  return <View style={{ width: style.width, height: style.height, alignItems: 'center', justifyContent: 'center' }}>
    {url === '' ? <Text style={{ color: colors.danger }}>{media.unavailable}</Text> :
      <ActivityIndicator color={colors.accent} />}
  </View>
}
