import { strict as assert } from 'node:assert'
import { test } from 'node:test'
import { linkAddress, roomLink, roomLinks } from '../src/platform/roomPath.ts'
import { decodeRoomPush } from '../src/sync/push.ts'

const origin = 'https://simplechat.test:9443'
const code = 'abcdef0198765432'.repeat(4)
const link = { code, origin }

test('a group call link must match the selected HTTPS origin and exact, opaque path', () => {
  const valid = linkAddress(link)
  const fallback = linkAddress(link, true)
  assert.deepEqual(roomLink(valid, origin), link)
  assert.deepEqual(roomLink(valid + '/', origin), link)
  assert.equal(roomLink(fallback, origin), undefined)
  assert.deepEqual(roomLink(fallback, origin, true), link)
  for (const bad of [valid + '?access_token=secret', valid + '#guest', valid + '0', valid.slice(0, -1),
    valid.replace('/call/', '/call//'), valid.replace('/call/', '/invite/'), valid.replace('/call/', '/call%2f'),
    valid.replace('9443', '9444'), valid.replace('https:', 'http:'), valid.replace('simplechat.test', 'simplechat.test.bad')]) {
    assert.equal(roomLink(bad, origin, true), undefined)
  }
  assert.equal(roomLink(valid), undefined)
  assert.equal(roomLink('http://simplechat/call/' + code, 'http://simplechat'), undefined)
})

test('verified intents are one-use and discarded when a new one is opened', () => {
  let changes = 0
  const stop = roomLinks.subscribe(() => changes++)
  roomLinks.set(link)
  assert.equal(roomLinks.current(), link)
  const other = { id: crypto.randomUUID() }
  roomLinks.set(other)
  assert.equal(roomLinks.current(), other)
  roomLinks.set()
  stop()
  assert.equal(roomLinks.current(), undefined)
  assert.equal(changes, 3)
})

test('a push can point to an existing meeting but cannot provide a join command or credentials', () => {
  const room_id = crypto.randomUUID()
  assert.deepEqual(decodeRoomPush({ kind: 'room', room_id, code, join: true }), { kind: 'room', id: room_id })
  for (const hint of [null, {}, { kind: 'call', room_id }, { kind: 'room', room_id: linkAddress(link) }]) {
    assert.equal(decodeRoomPush(hint), null)
  }
})
