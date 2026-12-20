import { strict as assert } from 'node:assert'
import { test } from 'node:test'
import { watchTransparency } from '../src/features/thread/transparency.ts'

function observe() {
  const request = Promise.withResolvers<boolean>()
  let listener: ((enabled: boolean) => void) | undefined
  const glass: boolean[] = []
  const dispose = watchTransparency({
    isReduceTransparencyEnabled: () => request.promise,
    addEventListener(event, callback) {
      assert.equal(event, 'reduceTransparencyChanged')
      listener = callback
      return { remove() { listener = undefined } }
    },
  }, enabled => glass.push(enabled))
  return { request, glass, dispose, change: (reduced: boolean) => listener?.(reduced) }
}

test('composer follows Reduce Transparency, including changes while editing', async () => {
  const { request, change, glass, dispose } = observe()
  request.resolve(true)
  await Promise.resolve()
  change(false)
  change(true)
  dispose()
  change(false)
  assert.deepEqual(glass, [false, true, false])
})

test('old accessibility queries do not override newer notifications or a closed thread', async () => {
  const active = observe()
  active.change(true)
  active.request.resolve(false)
  const closed = observe()
  closed.dispose()
  closed.request.resolve(false)
  await Promise.resolve()
  assert.deepEqual(active.glass, [false])
  assert.deepEqual(closed.glass, [])
  active.dispose()
})

test('unreadable transparency setting keeps the opaque background', async () => {
  const { request, glass, dispose } = observe()
  request.reject(Error('Unavailable'))
  await Promise.resolve()
  assert.deepEqual(glass, [false])
  dispose()
})
