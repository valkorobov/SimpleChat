import { VideoView, useVideoPlayer } from 'expo-video'

export function Player({ source }: { source: { uri: string; headers?: Record<string, string> } }) {
  const player = useVideoPlayer({ ...source, useCaching: false })
  return <VideoView style={{ width: '100%', height: '100%' }} player={player} nativeControls contentFit="contain" />
}
