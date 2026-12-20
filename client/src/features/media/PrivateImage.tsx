import { useEffect, useState, type ReactNode } from 'react'
import { ActivityIndicator, Image, Text, View, type ImageStyle } from 'react-native'
import { api, ApiError } from '../../api/transport'
import type { ImageBytes } from '../../api/transport/http'
import { imageSource } from '../../platform/privateImage'
import { useTheme } from '../../ui/theme'
import { media } from './strings'

// Keep private images scoped to the mounted row or viewer. A deleted message,
// revoked membership or replaced avatar immediately releases its local URL.
export function PrivateImage({ path, sessionId, style, fallback, cover, label, onFailure }: {
  path: string; sessionId: string; style: ImageStyle; fallback?: ReactNode; cover?: boolean
  label?: string; onFailure?: (denied: boolean) => void
}) {
  const { colors } = useTheme()
  const [url, setUrl] = useState<string>()
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    setUrl(undefined)
    void api.request<ImageBytes>(path, { sessionId, signal, binary: 'image' })
      .then(image => { if (!signal.aborted) setUrl(imageSource(image, signal)) })
      .catch(error => {
        if (signal.aborted) return
        setUrl('')
        onFailure?.(error instanceof ApiError && (error.status === 403 || error.status === 404))
      })
    return () => controller.abort()
  }, [path, sessionId, onFailure])
  if (url) return <Image style={style} source={{ uri: url }} resizeMode={cover ? 'cover' : 'contain'}
    testID={label ? 'viewer-image' : undefined} accessibilityLabel={label} accessibilityRole="image" accessible={!!label}
    onError={() => { setUrl(''); onFailure?.(false) }} />
  if (fallback) return fallback
  return <View style={{ width: style.width, height: style.height, alignItems: 'center', justifyContent: 'center' }}>
    {url === '' ? <Text style={{ color: colors.danger }}>{media.unavailable}</Text> :
      <ActivityIndicator color={colors.accent} />}
  </View>
}
