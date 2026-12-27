import { requireOptionalNativeModule } from 'expo'
import { getRandomBytesAsync, randomUUID } from 'expo-crypto'
import { File } from 'expo-file-system'
import * as SecureStore from 'expo-secure-store'
import { type Driver, unlock } from './manager'

const native = requireOptionalNativeModule<{ cacheDirectory(): Promise<string> }>('ChatInteractions')

type Secret = { binding: string; installation: string; secret: string }

// History retains its v1 keys and marker when upgrading. Drafts have their
// own lifetime and must never be purged during cache recovery or eviction.
export function createDriver(namespace: 'history' | 'drafts'): Driver {
  const name = namespace + '.sqlite'
  const key = 'simplechat.' + namespace + '.v1'
  const markerName = namespace === 'history' ? 'installation' : 'drafts-installation'

  function files(path: string) {
    const directory = encodeURI('file://' + path)
    const marker = new File(directory, markerName)
    const database = new File(directory, name)
    return {
      marker, database,
      purge() {
        let failed = false
        for (const file of [marker, database, ...['-wal', '-shm', '-journal'].map(part => new File(directory, name + part))]) {
          try {
            if (file.exists) file.delete()
          } catch { failed = true }
        }
        if (failed) throw new Error('Incomplete cache removal')
      },
    }
  }

  async function purge() {
    try {
      await SecureStore.deleteItemAsync(key)
    } finally {
      if (native?.cacheDirectory) files(await native.cacheDirectory()).purge()
    }
  }

  async function open(binding: string, create: boolean) {
    if (!native?.cacheDirectory) return
    const path = await native.cacheDirectory()
    const { marker, database } = files(path)
    const encoded = await SecureStore.getItemAsync(key)
    let entry: Secret | undefined
    if (encoded) {
      try { entry = JSON.parse(encoded) } catch { /* Recreate after a verified list. */ }
    }
    if (!entry || entry.binding !== binding || !database.exists || !marker.exists ||
      !entry.installation || entry.installation !== await marker.text()) {
      await purge()
      if (!create) return
      const bytes = await getRandomBytesAsync(32)
      const secret = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
      entry = { binding, installation: randomUUID(), secret }
      await marker.write(entry.installation)
      await SecureStore.setItemAsync(key, JSON.stringify(entry), {
        keychainAccessible: SecureStore.WHEN_UNLOCKED_THIS_DEVICE_ONLY,
      })
    }

    const { openDatabaseAsync } = await import('expo-sqlite')
    const db = await openDatabaseAsync(name, { useNewConnection: true }, path)
    try {
      await unlock(db, entry.secret)
      return db
    } catch (error) {
      await db.closeAsync()
      throw error
    }
  }

  return { open, purge }
}
