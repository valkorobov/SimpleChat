import type { CameraState, Source, ReceiveQuality } from './model.ts'

type Reply = { generation: number; request_id: string | null; reply_to: string | null; receive: boolean }
export type MediaState = Reply & { type: 'media'; camera: CameraState }
export type MediaV2 = Reply & { type: 'media_v2'; source: Source; state: CameraState; receive_limit: ReceiveQuality }

function uuid(value: unknown): value is string {
  return typeof value === 'string' && /^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i.test(value)
}

export function validMediaV2(value: unknown): value is MediaV2 {
  if (!value || typeof value !== 'object' || Object.keys(value).length !== 8) return false
  const m = value as MediaV2
  return m.type === 'media_v2' && Number.isSafeInteger(m.generation) && m.generation > 0 &&
    (m.receive_limit === 'auto' || m.receive_limit === '480p' || m.receive_limit === '360p') &&
    typeof m.receive === 'boolean' && (uuid(m.reply_to) || (m.reply_to === null && !m.receive)) &&
    (m.source === 'none' ? m.state === 'off' && m.request_id === null :
      (m.source === 'screen' || m.source === 'camera') && uuid(m.request_id) &&
      (m.state === 'requested' || m.state === 'on' || m.state === 'paused'))
}
