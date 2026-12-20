import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  resolveScheme, restoreMode, watchNativeAccessibility, watchWebAccessibility,
} from '../src/ui/preferences.ts'

test('only automatic mode follows OS changes and missing preferences default to light', () => {
  for (const system of [null, 'light', 'dark'] as const) {
    assert.equal(resolveScheme('system', system), system ?? 'light')
    assert.equal(resolveScheme('dark', system), 'dark')
    assert.equal(resolveScheme('light', system), 'light')
  }
})

test('restoring device storage never overwrites a more recent explicit selection', () => {
  assert.equal(restoreMode(undefined, 'dark'), 'dark')
  assert.equal(restoreMode(undefined, 'light'), 'light')
  assert.equal(restoreMode(undefined, 'unsupported'), 'system')
  assert.equal(restoreMode(undefined, null), 'system')
  assert.equal(restoreMode('system', 'dark'), 'system')
  assert.equal(restoreMode('dark', 'light'), 'dark')
})

function observeNative() {
  const movement = Promise.withResolvers<boolean>()
  const colors = Promise.withResolvers<boolean>()
  const motion: boolean[] = []
  const contrast: boolean[] = []
  const listeners = new Map<string, (enabled: boolean) => void>()
  const stop = watchNativeAccessibility({
    isReduceMotionEnabled: () => movement.promise,
    isDarkerSystemColorsEnabled: () => colors.promise,
    addEventListener(event, update) {
      listeners.set(event, update)
      return { remove() { listeners.delete(event) } }
    },
  }, enabled => motion.push(enabled), enabled => contrast.push(enabled))
  return { movement, colors, motion, contrast, stop, listeners }
}

test('iOS events supersede only the matching initial query and continue to update both flags', async () => {
  const { movement, colors, motion, contrast, listeners, stop } = observeNative()
  listeners.get('darkerSystemColorsChanged')!(true)
  movement.resolve(true)
  colors.resolve(false)
  await Promise.resolve()
  assert.deepEqual(motion, [true])
  assert.deepEqual(contrast, [true])
  listeners.get('reduceMotionChanged')!(false)
  listeners.get('darkerSystemColorsChanged')!(false)
  assert.deepEqual(motion, [true, false])
  assert.deepEqual(contrast, [true, false])
  stop()
})

test('a late native event, rejected query or initial result cannot update a disposed observer', async () => {
  const { movement, colors, motion, contrast, stop, listeners } = observeNative()
  const queued = listeners.get('reduceMotionChanged')!
  stop()
  assert.equal(listeners.size, 0)
  queued(true)
  movement.resolve(true)
  colors.reject(new Error('Unavailable'))
  await Promise.resolve()
  assert.deepEqual(motion, [])
  assert.deepEqual(contrast, [])
})

test('web media queries update in place and forced colors also require high contrast', () => {
  class Media extends EventTarget {
    matches = false
    set(value: boolean) {
      this.matches = value
      this.dispatchEvent(new Event('change'))
    }
  }
  const motion = new Media()
  const contrast = new Media()
  const forced = new Media()
  const queries = new Map([
    ['(prefers-reduced-motion: reduce)', motion],
    ['(prefers-contrast: more)', contrast],
    ['(forced-colors: active)', forced],
  ])
  motion.matches = true
  const flags = { motion: false, contrast: false }
  const stop = watchWebAccessibility(query => queries.get(query)!,
    value => { flags.motion = value }, value => { flags.contrast = value })
  assert.deepEqual(flags, { motion: true, contrast: false })
  contrast.set(true)
  motion.set(false)
  assert.deepEqual(flags, { motion: false, contrast: true })
  forced.set(true)
  contrast.set(false)
  assert.equal(flags.contrast, true)
  forced.set(false)
  assert.equal(flags.contrast, false)
  stop()
  motion.set(true)
  contrast.set(true)
  assert.deepEqual(flags, { motion: false, contrast: false })
})
