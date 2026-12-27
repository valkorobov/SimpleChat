import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import type { Chat } from '../src/api/chat.ts'
import type { Transport } from '../src/api/transport/http.ts'
import { nativeCalls } from '../src/features/calls/native.ts'
import type { NativeVoice } from '../src/platform/voice.ts'

const chat = { kind: 'direct', title: 'Алиса', chat_id: 'pair', membership_id: 'member', last_event_seq: '1' } as Chat
const settle = () => new Promise(resolve => setImmediate(resolve))

function setup(t: TestContext) {
  const commands: string[] = []
  const pending = Promise.withResolvers<void>()
  const permission = Promise.withResolvers<boolean>()
  let transition: (next: string) => void = () => {}
  const platform = {
    Alert: { alert() { commands.push('alert') } },
    AppState: {
      currentState: 'active',
      addEventListener(_type: string, handler: (state: string) => void) {
        transition = next => { platform.AppState.currentState = next; handler(next) }
        return { remove() {} }
      },
    },
  } as Parameters<typeof nativeCalls>[6]
  const voice = {
    bind() {}, enabled: () => true, endpointId: () => 'endpoint',
    registration: () => ({ device_secret: 'key' }), snapshot: () => null, error: () => null,
    prepareVideo() { commands.push('prepare'); return permission.promise },
    start(_id: string, _title: string, video: boolean) { commands.push(video ? 'video' : 'audio') },
    addListener() { return { remove() {} } },
  } as unknown as NativeVoice
  const api = {
    current: () => ({ session_id: 'session' }),
    async request(path: string) {
      if (path === '/calls') {
        commands.push('dial')
        await pending.promise
        return { call: { selected: true, call_id: 'id', requested_media: 'video' } }
      }
      if (path === '/calls/id/end') commands.push('end')
      return { enabled: true }
    },
  } as unknown as Transport
  const calls = nativeCalls(voice, api, 'https://test', 'session', () => 'uuid', () => {}, platform)
  t.after(calls.start())
  calls.dial(chat, true)
  return { commands, pending, permission, change: (state: string) => transition(state) }
}

test('returning from background while the video reservation is pending releases it without opening the camera', async t => {
  const { commands, pending, permission, change } = setup(t)
  permission.resolve(true)
  await settle()
  assert.deepEqual(commands, ['prepare', 'dial'])
  change('background')
  change('active')
  pending.resolve()
  await settle()
  assert.deepEqual(commands, ['prepare', 'dial', 'end'])
})

test('camera permission granted after a background transition cannot start a call', async t => {
  const { commands, permission, change } = setup(t)
  await settle()
  change('background')
  change('active')
  permission.resolve(true)
  await settle()
  assert.deepEqual(commands, ['prepare'])
})

test('a permission sheet alone does not cancel the video dial', async t => {
  const { commands, pending, permission, change } = setup(t)
  await settle()
  change('inactive')
  change('active')
  permission.resolve(true)
  pending.resolve()
  await settle()
  assert.deepEqual(commands, ['prepare', 'dial', 'video'])
})
