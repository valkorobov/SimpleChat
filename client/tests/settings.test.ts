import assert from 'node:assert/strict'
import { test } from 'node:test'
import { isSettingsPanel, openPage, pageKey, type SettingsPage } from '../src/features/settings/pages.ts'
import { formScrollDelta } from '../src/ui/formGeometry.ts'

test('settings accepts journal deep links and leaves conversation actions in their own stack', () => {
  assert.equal(isSettingsPanel({ eventId: 7 }), true)
  assert.equal(isSettingsPanel('blocked'), true)
  assert.equal(isSettingsPanel('notifications'), true)
  assert.equal(isSettingsPanel('profile'), true)
  assert.equal(isSettingsPanel('serviceInvites'), true)
  assert.equal(isSettingsPanel('invite'), false)
  assert.equal(isSettingsPanel('storage'), true)
  assert.equal(isSettingsPanel('appearance'), true)
  for (const other of [null, 'write', 'editGroup', { messageId: 'message' }, { rowMembershipId: 'row' }] as const) {
    assert.equal(isSettingsPanel(other), false)
  }
})

test('the device list returns to the journal entry that opened it', () => {
  const parent: SettingsPage[] = ['settings', 'journal', { eventId: 7 }]
  const stack = openPage(parent, 'devices')
  assert.deepEqual(stack.map(pageKey), ['settings', 'journal', 'event-7', 'devices'])
  assert.deepEqual(stack.slice(0, -1), parent)
  assert.deepEqual(openPage(stack, { eventId: 7 }), parent)
  assert.deepEqual(openPage(stack, 'journal'), ['settings', 'journal'])
  assert.equal(parent.length, 3)
})

test('repeated navigation and emergency completion do not duplicate native screens', () => {
  const stack: SettingsPage[] = ['settings', 'factors']
  assert.equal(openPage(stack, 'factors'), stack)
  assert.deepEqual(openPage(openPage(stack, 'emergency'), 'factors'), stack)
  assert.deepEqual(openPage(['devices'], 'trusted'), ['devices', 'trusted'])
  assert.deepEqual(openPage([{ eventId: 3 }], 'journal'), [{ eventId: 3 }, 'journal'])
})

test('a keyboard above a native sheet is measured in screen coordinates', () => {
  // iPhone 17, 62pt between the top of the screen and the sheet.
  assert.equal(formScrollDelta(874, 812, 566, 82, 431, 542 + 16), 54)
  assert.equal(formScrollDelta(874, undefined, 566, 82, 431, 542 + 16), 0)
  assert.equal(formScrollDelta(874, 812, 539, 82, 431, 542 + 16), 81)
})

test('large multi-line actions keep the active field visible, including when returning to an earlier error', () => {
  assert.equal(formScrollDelta(667, 637, 380, 82, 110, 515), 28)
  assert.equal(formScrollDelta(667, 637, 380, 82, 64, 170), -18)
  assert.equal(formScrollDelta(667, 637, 380, 82, 100, 350), 0)
})
