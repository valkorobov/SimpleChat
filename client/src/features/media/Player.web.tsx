export function Player({ source, preview, onFailure }: {
  source: { uri: string }; preview?: boolean; onFailure?: () => void
}) {
  return <video src={source.uri} controls={!preview} muted={preview} playsInline preload="metadata"
    disablePictureInPicture onError={() => onFailure?.()}
    style={{ width: '100%', height: '100%', objectFit: 'contain' }} />
}
