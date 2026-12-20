import { getDocumentAsync } from 'expo-document-picker'
import { File, Paths, Directory } from 'expo-file-system'
import { launchImageLibraryAsync, UIImagePickerPreferredAssetRepresentationMode } from 'expo-image-picker'
import { randomUUID } from 'expo-crypto'
import { shareAsync } from 'expo-sharing'
import { ActionSheetIOS } from 'react-native'
import { api } from '../api/transport'
import { media } from '../features/media/strings'
import { downloadName, type FileSource, type LocalFile } from '../sync/media'

export async function chooseFile(avatar = false, source?: FileSource): Promise<LocalFile | undefined> {
  const choice = avatar || source === 'library' ? 0 : source === 'documents' ? 1 :
    await new Promise<number>(resolve => ActionSheetIOS.showActionSheetWithOptions({
      options: [media.photos, media.files, media.cancel], cancelButtonIndex: 2,
    }, resolve))
  if (choice === 0) {
    const picked = await launchImageLibraryAsync({
      mediaTypes: avatar ? ['images'] : ['images', 'videos'], allowsEditing: avatar, aspect: [1, 1],
      preferredAssetRepresentationMode: UIImagePickerPreferredAssetRepresentationMode.Current, quality: 1,
    })
    if (picked.canceled) return
    const asset = picked.assets[0]
    const file = new File(asset.uri)
    const name = asset.fileName ?? file.name
    const extension = file.extension
    return { name: extension ? name.replace(/\.[^.]*$/, '') + extension : name, uri: asset.uri,
      size: file.size, mime: file.type || asset.mimeType || '' }
  }
  if (choice === 1) {
    const picked = await getDocumentAsync({ copyToCacheDirectory: true, type: '*/*' })
    if (picked.canceled) return
    const file = picked.assets[0]
    return { uri: file.uri, name: file.name, size: file.size ?? new File(file.uri).size,
      mime: file.mimeType ?? '', original: true }
  }
}

export function fileAvailable(file: LocalFile) {
  try { return new File(file.uri).exists } catch { return false }
}

export function releaseFile(file: LocalFile) {
  // Only release the picker's temporary copies owned by the application.
  if (!file.uri.startsWith(Paths.cache.uri.replace(/\/$/, '') + '/')) return
  try {
    const copy = new File(file.uri)
    if (copy.exists) copy.delete()
  } catch { /* iOS may have already reclaimed the cache. */ }
}

export async function transfer(file: LocalFile, url: string, headers: Record<string, string>,
  signal: AbortSignal, progress: (bytes: number) => void) {
  const result = await new File(file.uri).upload(url, {
    httpMethod: 'PUT', headers, signal, onProgress: data => progress(data.bytesSent),
  })
  if (result.status < 200 || result.status >= 300) throw new Error('upload_failed')
}

export async function download(sessionId: string, messageId: string, name: string, signal: AbortSignal) {
  const { uri, headers } = api.mediaSource(sessionId, messageId)
  const dir = new Directory(Paths.cache, randomUUID())
  dir.create()
  try {
    const file = new File(dir, downloadName(name))
    await File.downloadFileAsync(uri, file, { headers, signal })
    if (!signal.aborted && api.current()?.session_id === sessionId) await shareAsync(file.uri)
  } finally {
    if (dir.exists) dir.delete()
  }
}
