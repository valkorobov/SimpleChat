export type Format = 'file' | 'photo' | 'video'
export type Media =
  | { kind: Format; asset_id: string; name: string }
  | { kind: 'sticker'; sticker_id: string; label: string }

export type LocalFile = { name: string; size: number; mime: string; uri: string; file?: File }
export type UploadKind = Format | 'avatar'
export const MiB = 1024 * 1024
export const maxSize = { file: 100, video: 100, photo: 20, avatar: 5 }

// Only these formats support inline previews. A generic attachment is always
// transferred as opaque bytes, even when the OS reports an active content type.
const previewTypes: Record<string, string> = {
  jpg: 'image/jpeg', jpeg: 'image/jpeg', png: 'image/png', heic: 'image/heic', heif: 'image/heif',
  webp: 'image/webp', mp4: 'video/mp4', mov: 'video/quicktime',
}
const binary = 'application/octet-stream'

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
  const matches = !declared || declared === binary || declared === expected ||
    (expected === 'image/jpeg' && declared === 'image/jpg')
  const preview = !matches ? undefined : expected.startsWith('image/') ? 'photo'
    : expected.startsWith('video/') ? 'video' : undefined
  const kind = mode ?? preview ?? 'file'
  if (kind !== 'file' && (kind === 'avatar' ? 'photo' : kind) !== preview) {
    return { error: 'format' } as const
  }
  if (file.size > MiB * maxSize[kind]) return { error: kind } as const
  return { kind, mime: kind === 'file' ? binary : expected, size: file.size, name: file.name } as const
}
