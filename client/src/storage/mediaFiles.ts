import { AESEncryptionKey, AESSealedData, aesDecryptAsync, aesEncryptAsync, randomUUID } from 'expo-crypto'
import { Directory, File, Paths } from 'expo-file-system'
import type { MediaFiles } from './mediaIndex'

const root = new Directory(Paths.cache, 'SimpleChatMedia')
const filename = /^[a-f0-9-]{36}$/i
function location(name: string) {
  if (!filename.test(name)) throw new Error('Invalid local media identifier')
  return new File(root, name)
}

// Each complete AES-GCM box has its own random key held only in the encrypted
// index. A half-written file has no index entry and is swept on next open.
export const mediaFiles: MediaFiles = {
  list: () => root.exists ? root.list().map(entry => entry.name).filter(name => filename.test(name)) : [],
  size: name => location(name).size,
  async seal(data) {
    const key = await AESEncryptionKey.generate()
    const sealed = await aesEncryptAsync(new Uint8Array(data), key)
    const ciphertext = await sealed.combined()
    const secret = await key.encoded('base64')
    if (!root.exists) root.create({ intermediates: true, idempotent: true })
    const file = randomUUID()
    const target = location(file)
    try {
      await target.write(ciphertext)
      if (target.size !== ciphertext.byteLength) throw new Error('Incomplete media write')
      return { file, secret, bytes: ciphertext.byteLength }
    } catch (error) {
      if (target.exists) target.delete()
      throw error
    }
  },
  async open({ file, secret }) {
    const key = await AESEncryptionKey.import(secret, 'base64')
    const data = AESSealedData.fromCombined(await location(file).bytes())
    const plaintext = await aesDecryptAsync(data, key)
    return plaintext.slice().buffer
  },
  remove(name) {
    const target = location(name)
    if (target.exists) target.delete()
  },
  purge() { if (root.exists) root.delete() },
}
