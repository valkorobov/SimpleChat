import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { recognizeLocal, supportsLocal } from '../src/platform/transcription.web.ts'

const settle = () => new Promise(resolve => setImmediate(resolve))
const audio = () => Uint8Array.of(0, 0, 0, 12, 102, 116, 121, 112, 0, 0, 0, 0).buffer
const signal = () => new AbortController().signal

function setup(t: TestContext) {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const stub = (key: string, value: unknown) => {
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, key)
    Object.defineProperty(globalThis, key, { value, configurable: true })
    t.after(() => {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor)
      else Reflect.deleteProperty(globalThis, key)
    })
  }
  const hardware = { hardwareConcurrency: 4, deviceMemory: 4, connection: { saveData: false } }
  stub('isSecureContext', true)
  stub('navigator', hardware)
  const decoded = { numberOfChannels: 1, sampleRate: 16000, length: 16000, copyFromChannel() {} }
  stub('OfflineAudioContext', class { async decodeAudioData() { return decoded } })
  const workers: LocalWorker[] = []
  class LocalWorker {
    onmessage?: (event: { data: unknown }) => void
    onerror?: () => void
    stopped = false
    inputs: Float32Array[] = []
    constructor(url: string, options: WorkerOptions) {
      assert.equal(url, '/asr-worker.js')
      assert.equal(options.credentials, 'omit')
      workers.push(this)
    }
    postMessage(data: Float32Array, transfers: ArrayBuffer[]) {
      assert.ok(data instanceof Float32Array)
      assert.deepEqual(transfers, [data.buffer])
      this.inputs.push(data)
    }
    terminate() { this.stopped = true }
  }
  stub('Worker', LocalWorker)
  return { hardware, decoded, workers, tick: (ms: number) => t.mock.timers.tick(ms) }
}

test('unsupported hardware, invalid duration and data saver avoid model and audio work', async t => {
  const { hardware, workers } = setup(t)
  assert.deepEqual([0, 1, 300, 301, NaN].map(supportsLocal), [false, true, true, false, false])
  hardware.hardwareConcurrency = 2
  assert.equal(supportsLocal(1), false)
  hardware.hardwareConcurrency = 8
  hardware.deviceMemory = 2
  assert.equal(supportsLocal(1), false)
  Reflect.deleteProperty(hardware, 'deviceMemory')
  assert.equal(supportsLocal(1), true)
  hardware.connection.saveData = true
  await assert.rejects(recognizeLocal(audio(), 1, signal()))
  assert.equal(workers.length, 0)
})

test('only bounded mono M4A matching the duration can reach the worker', async t => {
  const { workers, decoded } = setup(t)
  for (const file of [new ArrayBuffer(12), new ArrayBuffer(4 * 1024 ** 2), new ArrayBuffer(0)]) {
    await assert.rejects(recognizeLocal(file, 1, signal()))
  }
  await assert.rejects(recognizeLocal(audio(), 300, signal()))
  decoded.numberOfChannels = 2
  await assert.rejects(recognizeLocal(audio(), 1, signal()))
  assert.equal(workers.length, 0)
})

test('one engine serves only serial requests, preserves silence and expires when idle', async t => {
  const { workers, tick } = setup(t)
  const first = recognizeLocal(audio(), 1, signal())
  await assert.rejects(recognizeLocal(audio(), 1, signal()))
  await settle()
  const [worker] = workers
  worker.onmessage?.({ data: true })
  worker.onmessage?.({ data: 'Привет' })
  assert.equal(await first, 'Привет')
  tick(59000)
  const second = recognizeLocal(audio(), 1, signal())
  await settle()
  tick(1000)
  assert.equal(worker.stopped, false)
  worker.onmessage?.({ data: '' })
  assert.equal(await second, '')
  assert.equal(workers.length, 1)
  assert.deepEqual(worker.inputs.map(pcm => pcm.length), [16000, 16000])
  tick(60000)
  assert.equal(worker.stopped, true)
})

test('cancellation during decode and inference discards late results; errors and timeouts release the engine', async t => {
  const { workers, tick } = setup(t)
  const early = new AbortController()
  const decoding = recognizeLocal(audio(), 1, early.signal)
  early.abort()
  await assert.rejects(decoding, { name: 'AbortError' })
  assert.equal(workers.length, 0)
  const late = new AbortController()
  const reading = recognizeLocal(audio(), 1, late.signal)
  await settle()
  const old = workers[0].onmessage!
  late.abort()
  await assert.rejects(reading, { name: 'AbortError' })
  assert.equal(workers[0].stopped, true)
  const next = recognizeLocal(audio(), 1, signal())
  await settle()
  old({ data: 'Old result' })
  workers[1].onerror?.()
  await assert.rejects(next)
  assert.equal(workers[1].stopped, true)
  const pending = recognizeLocal(audio(), 1, signal())
  await settle()
  workers[2].onmessage?.({ data: true })
  tick(10500)
  await assert.rejects(pending)
  assert.equal(workers[2].stopped, true)
})
