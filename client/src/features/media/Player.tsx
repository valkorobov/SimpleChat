import { useEventListener } from 'expo'
import { VideoView, useVideoPlayer } from 'expo-video'
import { useEffect } from 'react'

export function Player({ source, preview, onFailure }: {
  source: { uri: string; headers?: Record<string, string> }; preview?: boolean; onFailure?: () => void
}) {
  const player = useVideoPlayer({ ...source, useCaching: false }, player => {
    player.muted = !!preview
    player.allowsExternalPlayback = false
  })
  useEventListener(player, 'statusChange', ({ status }) => { if (status === 'error') onFailure?.() })
  useEffect(() => { if (player.status === 'error') onFailure?.() }, [player, onFailure])
  // The viewer already covers the screen. Do not let a second player window
  // outlive the message when its author deletes it or membership is revoked.
  return <VideoView style={{ width: '100%', height: '100%' }} player={player} nativeControls={!preview}
    contentFit="contain" fullscreenOptions={{ enable: false }} allowsPictureInPicture={false} />
}
