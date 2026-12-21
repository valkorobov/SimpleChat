import { ed25519 } from '@noble/curves/ed25519.js'
import { getRandomBytesAsync } from 'expo-crypto'
import * as SecureStore from 'expo-secure-store'
import { credentials, server } from '../../platform/credentials'
import { encode, type Pending } from './protocol'

// Only the pending request and its short-lived key survive a restart.
const index = 'simplechat.recovery.v1'
const item = (id: string) => index + '.' + id
const options = { keychainAccessible: SecureStore.WHEN_UNLOCKED_THIS_DEVICE_ONLY }

async function ids(): Promise<string[]> {
  return JSON.parse(await SecureStore.getItemAsync(index) ?? '[]')
}

type Saved = { origin?: string; request: Pending; secret: number[] }

function belongsHere(row: Saved) {
  return (row.origin ?? server.initial) === credentials.origin()
}

async function read(id: string): Promise<Saved | null> {
  return JSON.parse(await SecureStore.getItemAsync(item(id)) ?? 'null')
}

export async function generate() {
  const origin = credentials.origin()
  const seed = await getRandomBytesAsync(32)
  if (origin !== credentials.origin()) {
    seed.fill(0)
    throw new Error('server_changed')
  }
  return {
    public_key: encode(ed25519.getPublicKey(seed)),
    async save(request: Pending) {
      const key = item(request.request_id)
      let written = false
      try {
        const current = await ids()
        if (current.includes(request.request_id)) throw new Error('duplicate_recovery_request')
        await SecureStore.setItemAsync(key, JSON.stringify({ origin, request, secret: Array.from(seed) }), options)
        written = true
        await SecureStore.setItemAsync(index, JSON.stringify([...current, request.request_id]), options)
      } catch (reason) {
        if (written) await SecureStore.deleteItemAsync(key)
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
    if (row && Date.parse(row.request.expires_at) > Date.now()) {
      if (belongsHere(row)) active.push(row.request)
    } else await forget(id)
  }
  return active
}

export async function sign(id: string, input: Uint8Array) {
  const row = await read(id)
  if (!row || !belongsHere(row)) throw new Error('missing_recovery_key')
  const seed = Uint8Array.from(row.secret)
  try { return ed25519.sign(input, seed) }
  finally { seed.fill(0) }
}
