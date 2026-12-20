export type Format = 'file' | 'photo' | 'video'
export type Media =
  | { kind: Format; asset_id: string; name: string }
  | { kind: 'sticker'; sticker_id: string; label: string }

export type LocalFile = { name: string; size: number; mime: string; uri: string; file?: File }
export type UploadKind = Format | 'avatar'
export const MiB = 1024 * 1024
export const maxSize = { file: 100, video: 100, photo: 20, avatar: 5 }

const mimeTypes: Record<string, string> = {
  jpg: 'image/jpeg', jpeg: 'image/jpeg', png: 'image/png', heic: 'image/heic', heif: 'image/heif',
  webp: 'image/webp', mp4: 'video/mp4', mov: 'video/quicktime', txt: 'text/plain', csv: 'text/csv',
  pdf: 'application/pdf', zip: 'application/zip', mp3: 'audio/mpeg', m4a: 'audio/mp4', wav: 'audio/wav',
  ogg: 'audio/ogg', docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  pptx: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
  odt: 'application/vnd.oasis.opendocument.text', ods: 'application/vnd.oasis.opendocument.spreadsheet',
}

export function fileInfo(file: LocalFile, mode?: UploadKind) {
  const extension = file.name.match(/.\.([^.]+)$/)?.[1]?.toLowerCase() ?? ''
  const mime = Object.hasOwn(mimeTypes, extension) ? mimeTypes[extension] : ''
  const kind = mode ?? (mime.startsWith('image/') ? 'photo' : mime.startsWith('video/') ? 'video' : 'file')
  const declared = file.mime.toLowerCase().split(';')[0]
  const aliases: Record<string, string[]> = {
    csv: ['text/plain', 'application/vnd.ms-excel'], jpg: ['image/jpg'], jpeg: ['image/jpg'],
    m4a: ['audio/x-m4a'], wav: ['audio/x-wav'], ogg: ['application/ogg'], zip: ['application/x-zip-compressed'],
  }
  if (!mime || ((mode === 'avatar' || mode === 'photo') && !mime.startsWith('image/')) ||
      (mode === 'video' && !mime.startsWith('video/')) ||
      (declared && declared !== 'application/octet-stream' && declared !== mime && !aliases[extension]?.includes(declared))) {
    return { error: 'format' } as const
  }
  if (!Number.isSafeInteger(file.size) || file.size < 1) return { error: 'empty' } as const
  if (file.size > MiB * maxSize[kind]) return { error: kind } as const
  return { kind, mime, size: file.size, name: file.name } as const
}
