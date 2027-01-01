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

const absent = { state: 'absent' } as const

function localBook(options: {
  server?: boolean
  weak?: boolean
  status?(): VoiceTranscription
  recognize?(signal: AbortSignal): Promise<string>
  audioError?: Error
} = {}) {
  const calls: string[] = []
  const book = new Transcriptions(async (_member, _id, _signal, body) => {
    if (body) {
      calls.push('POST')
      assert.deepEqual(body, {})
      return ready
    }
    calls.push('GET')
    return options.status?.() ?? absent
  }, {
    mode: () => options.server === false ? 'device' : 'hybrid',
    supports: duration => !options.weak && duration === 5,
    audio: async (_member, message) => {
      calls.push('audio ' + message)
      if (options.audioError) throw options.audioError
      return new ArrayBuffer(16)
    },
    recognize: async (_audio, duration, signal) => {
      assert.equal(duration, 5)
      calls.push('recognize')
      return options.recognize ? options.recognize(signal) : ' Локальный текст '
    },
  })
  const reader = book.reader(scope, 'msg', 5)
  reader.attach(() => true)
  return { reader, calls, book }
}

test('rechecks access before showing a local result, caches only per membership and forgets closed entries', async () => {
  const { book, reader, calls } = localBook()
  assert.deepEqual(calls, [])
  reader.open()
  await flush()
  assert.deepEqual(reader.get(), { state: 'ready', local: true, text: 'Локальный текст' })
  reader.close()
  reader.open()
  await flush()
  assert.deepEqual(calls, ['GET', 'audio msg', 'recognize', 'GET', 'GET'])
  reader.close()
  const other = book.reader({ ...scope, membership_id: 'new' }, 'msg', 5)
  other.attach(() => true)
  other.open()
  await flush()
  book.forget(scope, 'msg')
  reader.open()
  await flush()
  assert.equal(calls.filter(item => item === 'recognize').length, 3)
})

test('reuse a shared job or shared result even when the device can run TinyASR', async () => {
  for (const status of [ready, { state: 'queued' }, { state: 'running' }, { state: 'no_speech' }] as const) {
    const { reader, calls } = localBook({ status: () => status })
    reader.open()
    await flush()
    assert.deepEqual(calls, ['GET'])
    assert.deepEqual(reader.get(), status)
    reader.close()
  }
  let checks = 0
  const { reader } = localBook({ status: () => ++checks === 1 ? absent : ready })
  reader.open()
  await flush()
  assert.deepEqual(reader.get(), ready)
})

test('weak hardware and engine failure use one fallback only when published, silence never does', async () => {
  for (const problem of [{ weak: true }, { recognize: async () => { throw Error('timeout') } }]) {
    for (const server of [true, false]) {
      const { reader, calls } = localBook({ ...problem, server })
      reader.open()
      await flush()
      assert.deepEqual(calls, ['GET', ...('weak' in problem ? [] : ['audio msg', 'recognize']), ...(server ? ['POST'] : [])])
      assert.deepEqual(reader.get(), server ? ready : { state: 'local_failed' })
    }
  }
  const { reader, calls } = localBook({ recognize: async () => '' })
  reader.open()
  await flush()
  assert.deepEqual(reader.get(), { state: 'no_speech' })
  assert.equal(calls.includes('POST'), false)
})

test('a live but unpublished server cannot override device-only recognition during rollout', async () => {
  const { reader, calls } = localBook({ server: false, status: () => ready })
  reader.open()
  await flush()
  assert.deepEqual(reader.get(), { state: 'ready', local: true, text: 'Локальный текст' })
  assert.deepEqual(calls, ['GET', 'audio msg', 'recognize', 'GET'])
})

test('no fallback after revoked access, including while audio loads or a local result is being computed', async () => {
  const revoked = new ApiError(403, 'denied')
  for (const stage of ['first', 'audio', 'last']) {
    let count = 0
    const { reader, calls } = localBook({
      audioError: stage === 'audio' ? revoked : undefined,
      status: () => {
        if (stage === 'first' || ++count > 1) throw revoked
        return absent
      },
    })
    reader.open()
    await flush()
    assert.equal(reader.get()?.state, 'unavailable')
    assert.equal(calls.includes('POST'), false)
  }
})

test('serialize local work and discard cancelled jobs before downloading more attachments', async () => {
  const pending = Promise.withResolvers<string>()
  let active: AbortSignal | undefined
  const { reader, book, calls } = localBook({ recognize: signal => {
    active = signal
    return pending.promise
  } })
  reader.open()
  await flush()
  assert.equal(reader.get()?.state, 'local')
  const second = book.reader(scope, 'second', 5)
  second.attach(() => true)
  second.open()
  await flush()
  assert.deepEqual(calls, ['GET', 'audio msg', 'recognize', 'GET'])
  second.close()
  book.forget(scope)
  assert.equal(active?.aborted, true)
  pending.reject(Error('cancelled'))
  await flush()
  assert.deepEqual(calls, ['GET', 'audio msg', 'recognize', 'GET'])
  assert.equal(reader.get(), undefined)
  assert.equal(second.get(), undefined)
})

test('a failed attachment read never starts server work and a new press retries on the device', async () => {
  const options = { audioError: new ApiError(503, 'unavailable') as Error | undefined }
  const { reader, calls } = localBook(options)
  reader.open()
  await flush()
  assert.equal(reader.get()?.state, 'local_failed')
  assert.deepEqual(calls, ['GET', 'audio msg'])
  options.audioError = undefined
  reader.open()
  await flush()
  assert.deepEqual(calls, ['GET', 'audio msg', 'GET', 'audio msg', 'recognize', 'GET'])
  assert.deepEqual(reader.get(), { state: 'ready', local: true, text: 'Локальный текст' })
})

test('returning from background after local cancellation only rechecks access', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const pending = Promise.withResolvers<string>()
  const { reader, calls } = localBook({ recognize: () => pending.promise })
  const leave = reader.attach(() => true)
  reader.open()
  await flush()
  leave()
  pending.resolve('Late result')
  await flush()
  reader.attach(() => true)
  t.mock.timers.tick(0)
  await flush()
  assert.deepEqual(reader.get(), absent)
  assert.deepEqual(calls, ['GET', 'audio msg', 'recognize', 'GET'])
})

test('the per-session local cache evicts old messages even when every reader was collapsed', async () => {
  const { book, calls } = localBook()
  const read = async (id: number) => {
    const reader = book.reader(scope, String(id), 5)
    reader.attach(() => true)
    reader.open()
    await flush()
    assert.equal(reader.get()?.state, 'ready')
    reader.close()
  }
  for (let id = 0; id < 13; id++) await read(id)
  await read(12)
  await read(0)
  assert.equal(calls.filter(item => item === 'audio 12').length, 1)
  assert.equal(calls.filter(item => item === 'audio 0').length, 2)
})
