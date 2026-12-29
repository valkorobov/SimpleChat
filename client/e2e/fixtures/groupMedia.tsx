import { MediaVideo, useRoomMedia, type RoomMedia, type RoomMediaOptions } from '../../src/features/groupCalls/media'

const { createRoot } = require('react-dom/client')

declare global {
  interface Window {
    join: (options: RoomMediaOptions) => void
    media?: RoomMedia
    leave: () => void
  }
}

// Bundle the same Web adapter and React renderers used by the app. No
// credentials or debug hooks are compiled into the shipping Expo bundle.
function Grid({ options }: { options: RoomMediaOptions }) {
  const media = useRoomMedia(options)
  window.media = media
  return <div style={{ display: 'flex', flexWrap: 'wrap' }}>
    {media.participants.map(p => <MediaVideo key={p.identity} identity={p.identity}
      style={{ width: 320, height: 180 }}/>)}
    {media.participants.filter(p => p.watching).map(p => <MediaVideo screen
      key={'screen-' + p.identity} identity={p.identity} style={{ width: 480, height: 270 }}/>)}
  </div>
}

window.join = options => {
  const root = createRoot(document.body.appendChild(document.createElement('main')))
  root.render(<Grid options={options}/>)
  window.leave = () => root.unmount()
}
