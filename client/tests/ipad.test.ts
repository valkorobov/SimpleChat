import assert from 'node:assert/strict'
import test from 'node:test'
import { sidebarWidth } from '../src/features/chatLayout.ts'
import { anchoredOffset, firstVisible } from '../src/features/thread/geometry.ts'

test('iPad fits both panes inside the current scene and honours compact width', () => {
  for (const width of [320, 600, 744, 759.5]) assert.equal(sidebarWidth('ipad', width, false, 1), 0)
  assert.equal(sidebarWidth('ipad', 1024, true, 1), 0)
  assert.equal(sidebarWidth('ipad', 760, false, 1), 320)
  assert.equal(sidebarWidth('ipad', 820, false, 1), 320)
  assert.equal(sidebarWidth('ipad', 1180, false, 1), 378)
  assert.equal(sidebarWidth('ipad', 1366, false, 1), 400)
})

test('Dynamic Type can grow the sidebar without squeezing the composer during live resizing', () => {
  for (let width = 760; width <= 1500; width += 0.5) {
    const normal = sidebarWidth('ipad', width, false, 1)
    const large = sidebarWidth('ipad', width, false, 2.8)
    assert.ok(large >= normal && normal >= 320 && large <= 400 && width - large >= 440)
  }
})

test('landscape iPhone keeps its stack and the web breakpoint and widths are unchanged', () => {
  assert.equal(sidebarWidth('phone', 956, false, 1), 0)
  assert.equal(sidebarWidth('web', 839, false, 1), 0)
  assert.equal(sidebarWidth('web', 840, false, 1), 300)
  assert.equal(sidebarWidth('web', 1050, false, 2), 336)
  assert.equal(sidebarWidth('web', 1440, false, 1), 380)
})

test('an iPad reading anchor is relative to the message pane, even when both edges move', () => {
  const view = { left: 320, right: 820, top: 76, bottom: 820 }
  const bounds = { left: 350, right: 720, top: 60, bottom: 130 }
  const anchor = firstVisible(view, new Map([
    ['offscreen', { getBoundingClientRect: () => ({ ...bounds, left: 0, right: 310 }) }],
    ['visible', { getBoundingClientRect: () => bounds }],
  ]))
  assert.deepEqual(anchor, { id: 'visible', offset: -16 })
  const compact = { left: 0, right: 420, top: 60, bottom: 600 }
  const wrapped = { left: 22, right: 345, top: 242, bottom: 335 }
  assert.equal(anchoredOffset(500, anchor!, wrapped, compact), 698)
})
