import assert from 'node:assert/strict'
import test from 'node:test'
import type { Message } from '../src/api/chat'
import type { Pending } from '../src/sync/outbox'
import { anchoredOffset, firstVisible, initialPlacement, inlineInput, inputLimits, intersect, readable } from '../src/features/thread/geometry.ts'
import { firstUnread, joins, newDay, rowKey, timeline } from '../src/features/thread/timeline.ts'

const viewport = { top: 100, bottom: 500, left: 20, right: 360 }
const bounds = (top: number, bottom: number, left = 40, right = 320) => ({ top, bottom, left, right })

test('receipts exclude the header, visual viewport edges, keyboard and composer', () => {
  const clipped = intersect(viewport, bounds(80, 414, 0, 390))
  assert.deepEqual(clipped, { ...viewport, bottom: 414 })
  assert.equal(readable(bounds(70, 90), clipped), false)
  assert.equal(readable(bounds(415, 435), clipped), false)
  assert.equal(readable(bounds(400, 430), clipped), false)
  assert.equal(readable(bounds(399, 429), clipped), true)
  assert.equal(readable(bounds(300, 322, 355, 410), clipped), false)
  assert.equal(readable(bounds(340, 365), bounds(353, 353)), false)
  assert.equal(readable(bounds(340, 365, 40, 40), clipped), false)
})

test('the floating jump control obscures only the actual intersection with the message', () => {
  const button = bounds(446, 490, 300, 344)
  assert.equal(readable(bounds(450, 470, 302, 336), viewport, button), false)
  assert.equal(readable(bounds(450, 470, 72, 152), viewport, button), true)
  assert.equal(readable(bounds(450, 470, 80, 340), viewport, button), true)
  assert.equal(readable(bounds(430, 452, 302, 336), viewport, button), true)
})

test('oversized messages count when half a viewport of their content is visible', () => {
  assert.equal(readable(bounds(310, 1120), viewport), false)
  assert.equal(readable(bounds(-540, 300), viewport), true)
  assert.equal(readable(bounds(-20, 2000), bounds(30, 34)), false)
})

test('anchors use message identity and a signed offset, including a partially clipped first message', () => {
  const cells = new Map([
    ['below', { getBoundingClientRect: () => bounds(600, 660) }],
    ['second', { getBoundingClientRect: () => bounds(175, 215) }],
    ['above', { getBoundingClientRect: () => bounds(20, 90) }],
    ['first', { getBoundingClientRect: () => bounds(70, 165) }],
  ])
  const anchor = firstVisible(viewport, cells)!
  assert.deepEqual(anchor, { id: 'first', offset: -30 })
  // Prepend 400 pt, then relayout after a width change. Do not double-compensate a native scroll.
  assert.equal(anchoredOffset(110, anchor, bounds(470, 565), viewport), 510)
  assert.equal(anchoredOffset(510, anchor, bounds(70, 165), viewport), 510)
  assert.equal(anchoredOffset(510, anchor, bounds(38, 133), viewport), 478)
  // Eight points of the first row were visible before opening the keyboard.
  assert.equal(anchoredOffset(510, anchor, bounds(70, 108), viewport), 510)
  assert.equal(anchoredOffset(510, anchor, bounds(70, 92), viewport), 480)
  cells.delete('first')
  assert.deepEqual(firstVisible(viewport, cells), { id: 'second', offset: 75 })
  assert.equal(firstVisible(bounds(216, 580), cells), undefined)
})

test('a late native top reset never confirms the first visible row as the saved anchor', () => {
  const saved = { id: 'm72', offset: -44 }
  const top = 2300
  const target = anchoredOffset(0, saved, bounds(top, top + 60), viewport)
  let previous: number | undefined
  const trace = [0, 0, 0, 0, 0, target, 0, target, target + 0.33].map(y => {
    const placement = initialPlacement(y, target, target + 200, previous)
    previous = placement === 'verify' ? target : undefined
    return placement
  })
  assert.deepEqual(trace, ['move', 'move', 'move', 'move', 'move', 'verify', 'move', 'verify', 'settled'])
  assert.equal(initialPlacement(target + 52, target + 52, target + 200, target), 'verify')
  assert.equal(initialPlacement(0, 0, 300, 0), 'settled')
})

test('a short feed and an unread fallback at the last row resume following new messages', () => {
  assert.equal(initialPlacement(0, 0, 0), 'verify')
  assert.equal(initialPlacement(0, 0, 0, 0), 'pinned')
  assert.equal(initialPlacement(399.67, 400, 400, 400), 'pinned')
  assert.equal(initialPlacement(399, 399, 410, 399), 'settled')
})

test('composer reserves space for the actual tray and caps six lines at the current text scale', () => {
  assert.deepEqual(inputLimits(480, 22, 0), { minHeight: 44, maxHeight: 154, maxTray: 220 })
  assert.equal(inputLimits(700, 32, 180).maxHeight, 214)
  const compact = inputLimits(282, 22, 144)
  assert.equal(compact.maxHeight, 66)
  assert.ok(compact.maxHeight + 144 + 8 + 56 <= 282)
  assert.equal(inputLimits(112, 22, 200).maxHeight, 44)
  assert.ok(inputLimits(112, 22, 200).maxTray + 8 + 44 <= 112)
})

test('a short landscape editor fits a full line and 44 pt controls above predictive text', () => {
  assert.equal(inlineInput(375, 91, 22), undefined)
  assert.equal(inlineInput(667, 0, 22), undefined)
  assert.equal(inlineInput(667, 122, 22), undefined)
  for (const line of [22, 47.8, 79]) {
    const limits = inlineInput(667, 91, line)
    assert.ok(limits)
    assert.ok(limits.maxTray + 2 * limits.inset <= 91)
    assert.ok(limits.maxHeight + 4 * limits.inset <= 91)
    assert.ok(limits.minHeight >= Math.max(44, line + 2 * limits.padding))
  }
})

const now = new Date(2026, 8, 7, 12).getTime()
const sent = (n: number, sender = 'other'): Message => ({
  chat_id: 'chat', sender_id: sender, message_id: 'm' + n, created_seq: String(n), updated_seq: String(n),
  created_at: new Date(now + n * 60_000).toISOString(), content_version: 1, kind: 'text',
  text: 'Текст', can_edit: false, can_delete: false,
})
const pending: Pending = { id: 'draft', chatId: 'chat', membershipId: 'member', createdAt: now + 240_000,
  text: 'Черновик', status: 'sending' }

test('a visual run never crosses senders, dates, unread boundaries, deletions or a manual retry', () => {
  const previous = sent(1)
  assert.equal(joins(previous, sent(6), 'me', false), true)
  assert.equal(joins(previous, sent(7), 'me', false), false)
  assert.equal(joins(previous, sent(2, 'me'), 'me', false), false)
  assert.equal(joins(previous, sent(2), 'me', true), false)
  assert.equal(joins(previous, { ...sent(2), deleted_at: previous.created_at }, 'me', false), false)
  assert.equal(joins(sent(1, 'me'), pending, 'me', false), true)
  assert.equal(joins(sent(1, 'me'), { ...pending, status: 'offline' }, 'me', false), false)
  assert.equal(newDay(sent(720), sent(719)), true)
  assert.equal(joins(sent(719), sent(720), 'me', false), false)
})

test('the opening unread boundary ignores later arrivals, earlier pages and deletions at different times', () => {
  const boundary = { count: 2, read: '2', last: '7' }
  const visible = [sent(5, 'me'), sent(6), sent(8)]
  assert.equal(firstUnread(visible, boundary, 'me'), -1)
  const older = { ...sent(4), deleted_at: sent(6).created_at, updated_seq: '7' }
  assert.equal(firstUnread([sent(1), sent(3), older, ...visible], boundary, 'me'), 1)
  const deletedLater = { ...sent(3), deleted_at: sent(9).created_at, updated_seq: '9' }
  assert.equal(firstUnread([sent(1), deletedLater, older, ...visible], boundary, 'me'), 4)
})

test('a receipt arriving before the local send settles replaces the pending copy only for its author', () => {
  const copy = { ...sent(4), client_message_id: pending.id }
  assert.deepEqual(timeline([copy], [pending], 'me').map(rowKey), ['m4', 'draft'])
  assert.deepEqual(timeline([{ ...copy, sender_id: 'me' }], [pending], 'me').map(rowKey), ['m4'])
})
