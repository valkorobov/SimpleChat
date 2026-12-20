import { api } from '../api/transport'
import { downloadName, type FileSource, type LocalFile } from '../sync/media'

export function chooseFile(avatar = false, _source?: FileSource): Promise<LocalFile | undefined> {
  return new Promise(resolve => {
    const input = document.createElement('input')
    input.type = 'file'
    if (avatar) input.accept = 'image/*'
    input.oncancel = () => resolve(undefined)
    input.onchange = () => {
      const file = input.files?.[0]
      resolve(file && { name: file.name, mime: file.type, size: file.size, uri: URL.createObjectURL(file), file })
    }
    input.click()
  })
}

export function fileAvailable(file: LocalFile) {
  return !!file.file
}

export function releaseFile(file: LocalFile) {
  URL.revokeObjectURL(file.uri)
}

export function transfer(file: LocalFile, url: string, headers: Record<string, string>,
  signal: AbortSignal, progress: (bytes: number) => void): Promise<void> {
  return new Promise((resolve, reject) => {
    if (!file.file || signal.aborted) return reject(new Error('cancelled'))
    const request = new XMLHttpRequest()
    request.open('PUT', url)
    for (const [key, value] of Object.entries(headers)) request.setRequestHeader(key, value)
    request.timeout = 600_000
    request.upload.onprogress = event => progress(event.loaded)
    request.onload = () => request.status >= 200 && request.status < 300 ? resolve() : reject(new Error('upload_failed'))
    request.onerror = request.ontimeout = request.onabort = () => reject(new Error('interrupted'))
    const abort = () => request.abort()
    signal.addEventListener('abort', abort)
    request.onloadend = () => signal.removeEventListener('abort', abort)
    request.send(file.file)
  })
}

export async function download(sessionId: string, messageId: string, name: string, signal: AbortSignal) {
  const data = await api.request<Blob>('/messages/' + messageId + '/attachment?variant=content',
    { binary: true, sessionId, signal, activity: true })
  if (signal.aborted || api.current()?.session_id !== sessionId) return
  const link = document.createElement('a')
  link.download = downloadName(name)
  link.href = URL.createObjectURL(data)
  link.click()
  setTimeout(() => URL.revokeObjectURL(link.href), 1000)
}
