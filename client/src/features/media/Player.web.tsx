export function Player({ source }: { source: { uri: string } }) {
  return <video src={source.uri} controls playsInline preload="metadata"
    style={{ width: '100%', height: '100%', objectFit: 'contain' }} />
}
