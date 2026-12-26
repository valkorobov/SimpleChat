import assert from 'node:assert/strict'
import test from 'node:test'
import { canReplyTo } from '../src/features/groups/permissions.ts'
import { replySwipe } from '../src/features/thread/replySwipe.ts'

test('reply requires an available server message, a writable chat and an advertised capability', () => {
  const sent = { message_id: 'm' }
  assert.equal(canReplyTo(sent, false, true), true)
  assert.equal(canReplyTo(undefined, false, true), false)
  assert.equal(canReplyTo({ ...sent, deleted_at: '2026-01-01' }, false, true), false)
  assert.equal(canReplyTo(sent, true, true), false)
  assert.equal(canReplyTo(sent, false, false), false)
})

test('reply leaves taps, vertical scroll, back gestures and diagonal drags alone', () => {
  assert.equal(replySwipe(120, -6, 3), 'pending')
  assert.equal(replySwipe(120, 0, -90), 'cancel')
  assert.equal(replySwipe(120, 65, 2), 'cancel')
  assert.equal(replySwipe(120, -80, 65), 'cancel')
  assert.equal(replySwipe(12, -80, 0), 'cancel')
})

test('only the final leftward distance commits a reply, reversing the drag disarms it', () => {
  assert.equal(replySwipe(160, -15, 2), 'drag')
  assert.equal(replySwipe(160, -64, -5), 'commit')
  assert.equal(replySwipe(160, -100, 8), 'commit')
  assert.equal(replySwipe(160, -63, 1), 'drag')
  assert.equal(replySwipe(160, 0, 0), 'pending')
})
