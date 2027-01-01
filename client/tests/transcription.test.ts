import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import type { VoiceTranscription } from '../src/api/media.ts'
import { ApiError } from '../src/api/transport/http.ts'
import { pollDelay, Transcriptions } from '../src/sync/transcription.ts'

const scope = { chat_id: 'group', membership_id: 'old' }
const ready = { state: 'ready', text: 'Привет!' } as const
const flush = () => new Promise(resolve => setImmediate(resolve))

function setup(t: TestContext, ...results: (VoiceTranscription | Error)[]) {
  t.mock.timers.enable({ apis: ['Date', 'setTimeout'], now: 0 })
  const requests: unknown[] = []
  const book = new Transcriptions(async (membership, message, signal, body) => {
    assert.equal(membership, scope.membership_id)
    assert.equal(message, 'msg')
    assert.equal(signal.aborted, false)
    requests.push(body ?? 'GET')
    const result = results.shift()
    if (!result || result instanceof Error) throw result
    return result
  })
  const reader = book.reader(scope, 'msg')
  const tick = async (ms: number) => { t.mock.timers.tick(ms); await flush() }
  return { requests, reader, book, tick }
}

test('polls only one visible user-opened job, stops on collapse, and shares no state with another membership', async t => {
  const { requests, reader, book, tick } = setup(t, { state: 'queued', poll_after_ms: 10 },
    { state: 'running', poll_after_ms: 50000 }, ready)
  let visible = true
  const pause = reader.attach(() => visible)
  await tick(5000)
  assert.deepEqual(requests, [])
  reader.open()
  reader.open()
  await flush()
  assert.equal(reader.get()?.state, 'queued')
  assert.equal(book.reader(scope, 'msg'), reader)
  assert.equal(book.reader({ ...scope, membership_id: 'new' }, 'msg').get(), undefined)
  visible = false
  await tick(3000)
  assert.deepEqual(requests, [{}])
  visible = true
  await tick(2000)
  assert.equal(reader.get()?.state, 'running')
  assert.equal(pollDelay(1), 2000)
  assert.equal(pollDelay(99999), 10000)
  reader.close()
  await tick(30000)
  assert.equal(reader.get(), undefined)
  assert.deepEqual(requests, [{}, 'GET'])
  pause()
})

test('lost POST checks status and requires a press for both absent and retryable failures', async t => {
  const { requests, reader, tick } = setup(t, new ApiError(0, 'network_error'), { state: 'absent' },
    { state: 'failed', retryable: true, retry_of: 'opaque' }, ready)
  reader.attach(() => true)
  reader.open()
  await flush()
  await tick(2000)
  assert.equal(reader.get()?.state, 'absent')
  await tick(90000)
  reader.open()
  await flush()
  assert.deepEqual(reader.get(), { state: 'failed', retry: 'opaque' })
  reader.open()
  await flush()
  assert.deepEqual(requests, [{}, 'GET', {}, { retry_of: 'opaque' }])
  assert.deepEqual(reader.get(), ready)
})

test('hiding a result forgets its text and resuming requires a fresh GET', async t => {
  const { requests, book, reader, tick } = setup(t, ready, new ApiError(409, 'stale_membership'))
  const leave = reader.attach(() => true)
  reader.open()
  await flush()
  assert.deepEqual(reader.get(), ready)
  leave()
  assert.deepEqual(reader.get(), { state: 'checking' })
  await tick(60000)
  assert.deepEqual(requests, [{}])
  book.reader(scope, 'msg').attach(() => true)
  await tick(0)
  assert.deepEqual(requests, [{}, 'GET'])
  assert.deepEqual(reader.get(), { state: 'unavailable' })
  assert.equal(book.reader(scope, 'msg').get(), undefined)
})

test('a late network response cannot restore deleted, revoked or signed-out transcripts', async () => {
  for (const reason of ['delete', 'revoke', 'signout']) {
    const reply = Promise.withResolvers<VoiceTranscription>()
    let current: AbortSignal | undefined
    const book = new Transcriptions(async (_, __, signal) => {
      current = signal
      return reply.promise
    })
    const reader = book.reader(scope, 'msg')
    reader.attach(() => true)
    reader.open()
    assert.equal(current?.aborted, false)
    book.forget(reason === 'signout' ? undefined : scope, reason === 'delete' ? 'msg' : undefined)
    assert.equal(current?.aborted, true)
    reply.resolve(ready)
    await flush()
    assert.equal(reader.get(), undefined)
    assert.equal(book.reader(scope, 'msg').get(), undefined)
  }
})

test('revoking a membership clears scheduled checks and another session starts collapsed', async t => {
  const { requests, reader, book, tick } = setup(t, { state: 'running', poll_after_ms: 2400 }, ready)
  reader.attach(() => true)
  reader.open()
  await flush()
  const otherSession = new Transcriptions(async () => ready)
  const otherReader = otherSession.reader(scope, 'msg')
  otherReader.attach(() => true)
  assert.equal(otherReader.get(), undefined)
  otherReader.open()
  await flush()
  book.forget(scope)
  await tick(30000)
  assert.deepEqual(requests, [{}])
  assert.equal(reader.get(), undefined)
  assert.deepEqual(otherReader.get(), ready)
  otherSession.forget()
  assert.equal(otherReader.get(), undefined)
})

test('a failed status check stops polling and the next press only reads the same job', async t => {
  const { requests, reader, tick } = setup(t, { state: 'running' }, new ApiError(503, 'unavailable'), ready)
  reader.attach(() => true)
  reader.open()
  await flush()
  await tick(4000)
  assert.equal(reader.get()?.state, 'offline')
  await tick(60000)
  assert.deepEqual(requests, [{}, 'GET'])
  reader.open()
  await flush()
  assert.deepEqual(requests, [{}, 'GET', 'GET'])
  assert.deepEqual(reader.get(), ready)
})

test('a 429 pauses reads, including across visibility changes, then resolves silence without a POST', async t => {
  const { requests, reader, tick } = setup(t,
    new ApiError(429, 'rate_limited', undefined, undefined, '35'), { state: 'no_speech' })
  const hide = reader.attach(() => true)
  reader.open()
  await flush()
  assert.equal(reader.get()?.state, 'limited')
  hide()
  reader.attach(() => true)
  await tick(0)
  await tick(34999)
  assert.deepEqual(requests, [{}])
  await tick(1)
  await tick(100000)
  assert.deepEqual(requests, [{}, 'GET'])
  assert.equal(reader.get()?.state, 'no_speech')
})
