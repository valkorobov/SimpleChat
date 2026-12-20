import assert from 'node:assert/strict'
import test from 'node:test'
import { menuPlacement } from '../src/ui/menuPlacement.ts'

const view = { left: 0, top: 0, width: 1440, height: 900 }
const menu = { width: 320, height: 280 }

test('a keyboard menu stays beside the control and flips above it near the bottom', () => {
  const control = { left: 120, top: 200, width: 44, height: 44 }
  assert.deepEqual(menuPlacement(view, menu, control), { left: 120, top: 248 })
  assert.deepEqual(menuPlacement(view, menu, { ...control, left: 1360, top: 830 }), { left: 1084, top: 546 })
})

test('a pointer menu follows the click relative to the row after reflow', () => {
  const row = { left: 10, top: 100, width: 360, height: 68 }
  const point = { x: 208, y: 30 }
  assert.deepEqual(menuPlacement(view, menu, row, point), { left: 218, top: 134 })
  assert.deepEqual(menuPlacement(view, menu, { ...row, width: 180, top: 160 }, point), { left: 190, top: 194 })
})

test('a menu fits in the visible area at both sides of the breakpoint and with a zoom offset', () => {
  for (const width of [320, 720, 839, 840, 1440]) {
    const area = { left: 75, top: 160, width, height: 320 }
    const panel = { width: Math.min(width - 16, 410), height: 304 }
    for (const x of [0, width / 2, width]) for (const y of [0, 100, 320]) {
      const { left, top } = menuPlacement(area, panel, { left: x, top: y, width: 50, height: 48 })
      assert.ok(left >= area.left + 8 && left + panel.width <= area.left + width - 8)
      assert.ok(top >= area.top + 8 && top + panel.height <= area.top + area.height - 8)
    }
  }
})
