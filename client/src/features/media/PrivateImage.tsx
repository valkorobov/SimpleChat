import { useContext, useEffect, useState, useSyncExternalStore, type ReactNode } from 'react'
import { Image, Platform, View, type ImageStyle } from 'react-native'
import { api, ApiError } from '../../api/transport'
import type { ImageBytes } from '../../api/transport/http'
import { imageSource } from '../../platform/privateImage'
import { mediaCache, type MediaKey } from '../../storage/media'
import { AppText, Loading, Spinner } from '../../ui/controls'
import { useTheme } from '../../ui/theme'
import { MediaOwner } from '../offline/MediaOwner'
import { resolveImage } from './images'
import { media } from './strings'

type Props = {
  path?: string; sessionId?: string; cacheKey?: MediaKey; testID?: string
  style: ImageStyle; fallback?: ReactNode; cover?: boolean
  label?: string; onFailure?: (denied: boolean) => void
}

// A new owner, revision, or read-only boundary drops the old image before
// paint. Do not retain a decrypted URL for the next row or viewer.
export function PrivateImage(props: Props) {
  const access = useContext(MediaOwner)
  const revision = useSyncExternalStore(mediaCache.subscribe, mediaCache.revision, mediaCache.revision)
  const key = JSON.stringify([props.cacheKey, props.path, props.sessionId, access, access?.readOnly && revision])
  return <ImageContent key={key} {...props} />
}

function ImageContent({ path, sessionId, cacheKey, testID, style, fallback, cover, label, onFailure }: Props) {
  const access = useContext(MediaOwner)
  const { colors } = useTheme()
  const [url, setUrl] = useState<string>()
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    const network = path && sessionId ? {
      sessionId, fetch: (shared: AbortSignal) => api.request<ImageBytes>(path, { sessionId, signal: shared, binary: 'image' }),
    } : undefined
    void resolveImage(mediaCache, access, cacheKey, signal, network)
      .then(image => {
        if (signal.aborted) return
        setUrl(image ? imageSource(image, signal) : '')
        if (!image) onFailure?.(false)
      })
      .catch(error => {
        if (signal.aborted) return
        setUrl('')
        onFailure?.(error instanceof ApiError && (error.status === 403 || error.status === 404))
      })
    return () => controller.abort()
  }, [onFailure])
  // React Native Web already creates an img with the label as its alt text.
  if (url) return <Image style={style} source={{ uri: url }} resizeMode={cover ? 'cover' : 'contain'}
    testID={testID ?? (label ? 'viewer-image' : undefined)} accessibilityLabel={label} accessible={!!label}
    accessibilityRole={Platform.OS === 'web' ? undefined : 'image'}
    onError={() => { setUrl(''); onFailure?.(false) }} />
  if (fallback) return fallback
  return <View style={{ width: style.width, height: style.height, alignItems: 'center', justifyContent: 'center' }}>
    {url === '' ? <AppText tone="danger">{media.unavailable}</AppText> :
      label ? <Loading text={media.loadingPhoto} /> : <Spinner color={colors.accent} />}
  </View>
}
