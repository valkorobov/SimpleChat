export type Format = 'file' | 'photo' | 'video' | 'voice'
export type Media =
  | { kind: Format; asset_id: string; name: string }
  | { kind: 'sticker'; sticker_id: string; label: string }

export type FileSource = 'library' | 'documents'
export type LocalFile = { name: string; size: number; mime: string; uri: string; file?: File; original?: boolean }
export type UploadKind = Format | 'avatar'
export type UploadPhase = 'preparing' | 'transfer' | 'checking' | 'ready' | 'failed' | 'rejected' | 'original'
export const MiB = 1024 * 1024
export const maxSize = { voice: 10, file: 100, video: 100, photo: 20, avatar: 5 }

// Only these formats support inline previews. A generic attachment is always
// transferred as opaque bytes, even when the OS reports an active content type.
const previewTypes: Record<string, string> = {
  jpg: 'image/jpeg', jpeg: 'image/jpeg', png: 'image/png', heic: 'image/heic', heif: 'image/heif',
  webp: 'image/webp', mp4: 'video/mp4', mov: 'video/quicktime',
}
const binary = 'application/octet-stream'

export function transferred(sent: number, size: number) {
  const count = Number.isFinite(sent) ? Math.min(Math.max(0, Math.floor(sent)), size) : 0
  return { sent: count, percent: size > 0 ? Math.floor(count * 100 / size) : 0 }
}

// Neither the system share sheet nor the browser should interpret a suggested
// name as a path. Only the name changes. The document remains opaque bytes.
export function downloadName(value: string) {
  const name = value.replace(/[/\\:\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]/gu, '_').trim()
  return !name || name === '.' || name === '..' ? 'file' : name
}

export function fitPhoto(width: number, height: number, ratio: number) {
  if (!Number.isFinite(ratio) || ratio <= 0) return { width, height }
  const fitted = Math.min(width, height * ratio)
  return { width: fitted, height: fitted / ratio }
}

export function fileInfo(file: LocalFile, mode?: UploadKind) {
  const name = file.name.trim()
  if (!name || name === '.' || name === '..' || [...file.name].length > 255 ||
      /[/\\\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]/u.test(file.name)) {
    return { error: 'name' } as const
  }
  if (!Number.isSafeInteger(file.size) || file.size < 1) return { error: 'empty' } as const
  const extension = file.name.match(/.\.([^.]+)$/)?.[1]?.toLowerCase() ?? ''
  const expected = Object.hasOwn(previewTypes, extension) ? previewTypes[extension] : ''
  const declared = file.mime.toLowerCase().split(';')[0].trim()
  if (mode === 'voice') {
    if (!((extension === 'm4a' && declared === 'audio/mp4') || (extension === 'webm' && declared === 'audio/webm'))) {
      return { error: 'format' } as const
    }
    if (file.size > MiB * maxSize.voice) return { error: 'voice' } as const
    return { kind: mode, mime: declared, size: file.size, name: file.name } as const
  }
  const matches = !declared || declared === binary || declared === expected ||
    (expected === 'image/jpeg' && declared === 'image/jpg')
  const preview = !matches ? undefined : expected.startsWith('image/') ? 'photo'
    : expected.startsWith('video/') ? 'video' : undefined
  const kind = mode ?? (file.original ? 'file' : preview ?? 'file')
  if (kind !== 'file' && (kind === 'avatar' ? 'photo' : kind) !== preview) {
    return { error: 'format' } as const
  }
  if (file.size > MiB * maxSize[kind]) return { error: kind } as const
  return { kind, mime: kind === 'file' ? binary : expected, size: file.size, name: file.name } as const
}
