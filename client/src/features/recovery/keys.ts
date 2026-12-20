import { ed25519 } from '@noble/curves/ed25519.js'
import { getRandomBytesAsync } from 'expo-crypto'
import * as SecureStore from 'expo-secure-store'
import { encode, type Pending } from './protocol'

// Only the pending request and its short-lived key survive a restart.
const index = 'simplechat.recovery.v1'
const item = (id: string) => index + '.' + id
const options = { keychainAccessible: SecureStore.WHEN_UNLOCKED_THIS_DEVICE_ONLY }

async function ids(): Promise<string[]> {
  return JSON.parse(await SecureStore.getItemAsync(index) ?? '[]')
}

async function read(id: string): Promise<{ request: Pending; secret: number[] } | null> {
  return JSON.parse(await SecureStore.getItemAsync(item(id)) ?? 'null')
}

export async function generate() {
  const seed = await getRandomBytesAsync(32)
  return {
    public_key: encode(ed25519.getPublicKey(seed)),
    async save(request: Pending) {
      const current = await ids()
      const key = item(request.request_id)
      try {
        await SecureStore.setItemAsync(key, JSON.stringify({ request, secret: Array.from(seed) }), options)
        await SecureStore.setItemAsync(index, JSON.stringify([...current, request.request_id]), options)
      } catch (reason) {
        await SecureStore.deleteItemAsync(key)
        throw reason
      } finally { seed.fill(0) }
    },
  }
}

export async function forget(id: string) {
  await SecureStore.deleteItemAsync(item(id))
  const keep = (await ids()).filter(key => key !== id)
  await SecureStore.setItemAsync(index, JSON.stringify(keep), options)
}

export async function pending(): Promise<Pending[]> {
  const active = []
  for (const id of await ids()) {
    const row = await read(id)
    if (row && Date.parse(row.request.expires_at) > Date.now()) active.push(row.request)
    else await forget(id)
  }
  return active
}

export async function sign(id: string, input: Uint8Array) {
  const row = await read(id)
  if (!row) throw new Error('missing_recovery_key')
  const seed = Uint8Array.from(row.secret)
  try { return ed25519.sign(input, seed) }
  finally { seed.fill(0) }
}
