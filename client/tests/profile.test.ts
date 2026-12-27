import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  applied, biography, changedFields, editProfile, keepEdits, profileUpdate, username, validBio, validDisplayName,
} from '../src/sync/profile.ts'

const owner = {
  account_id: 'maria', username: 'maria', display_name: 'Мария', bio: 'Читаю',
  profile_version: 12, can_edit_profile: true, can_change_username: true, username_change_available_at: null,
}

test('username normalization strips one optional @ and admits only the ASCII alphabet, digits and underscore', () => {
  assert.equal(username(' @MASHA_1 \n'), 'masha_1')
  assert.equal(username('A'.repeat(32)), 'a'.repeat(32))
  assert.equal(username('1234'), '1234')
  for (const bad of ['', '@bcd', 'a'.repeat(33), '@@maria', 'a-bc', 'mariа', 'Kate', 'a bc', '@ user']) {
    assert.equal(username(bad), null)
  }
})

test('display name and biography count Unicode code points and normalize multiline input', () => {
  assert.ok(validDisplayName('  ' + '🌵'.repeat(80) + '  '))
  assert.ok(validBio('🌵'.repeat(160)))
  for (const invalid of ['\n ', '🌵'.repeat(81), 'a\nb', 'a\u007fb', '\ud800']) assert.ok(!validDisplayName(invalid))
  for (const invalid of ['a\tb', 'a\u007fb', '\udc01', '🌵'.repeat(161)]) assert.ok(!validBio(invalid))
  assert.equal(biography(' \r\nА\rБ\r\nВ \n'), 'А\nБ\nВ')
  assert.equal(biography('  \n'), null)
})

test('text and rename are separate versioned requests, empty bio is an explicit null', () => {
  const draft = editProfile(owner)
  const same = { ...draft, display_name: ' Мария ', bio: 'Читаю\n', username: '@MARIA' }
  assert.equal(profileUpdate(same, 'text'), undefined)
  assert.equal(profileUpdate(same, 'username'), undefined)
  const changed = { ...draft, username: '@MashA', display_name: ' Маша ', bio: ' ' }
  assert.deepEqual(profileUpdate(changed, 'text'), { expected_version: 12, display_name: 'Маша', bio: null })
  assert.deepEqual(profileUpdate(changed, 'username'), { expected_version: 12, username: 'masha' })
  assert.equal(profileUpdate({ ...changed, display_name: '' }, 'text'), undefined)
  assert.equal(profileUpdate({ ...changed, username: '??' }, 'username'), undefined)
  const updated = keepEdits(changed, { ...owner, display_name: 'Маша', bio: null, profile_version: 13 }, 'text')
  assert.deepEqual(changedFields(updated), { display_name: false, bio: false, username: true })
  assert.deepEqual(profileUpdate(updated, 'username'), { expected_version: 13, username: 'masha' })
})

test('an explicit conflict resolution only carries forward local edits, preserving other server changes', () => {
  const draft = { ...editProfile(owner), bio: 'Пишу' }
  const current = { ...owner, username: 'masha', display_name: 'Маша', bio: 'Рисую', profile_version: 13 }
  assert.deepEqual(profileUpdate(draft, 'text'), { expected_version: 12, bio: 'Пишу' })
  const next = keepEdits(draft, current)
  assert.equal(next.display_name, 'Маша')
  assert.equal(next.username, 'masha')
  assert.deepEqual(profileUpdate(next, 'text'), { expected_version: 13, bio: 'Пишу' })
})

test('a lost response is confirmed only by a newer version matching each submitted field', () => {
  const update = { expected_version: 12, bio: null, display_name: 'Маша' }
  const after = { ...owner, display_name: 'Маша', bio: null, profile_version: 13 }
  assert.ok(applied(update, after))
  assert.ok(!applied(update, { ...after, profile_version: 12 }))
  assert.ok(!applied(update, { ...after, bio: 'Другое' }))
  assert.ok(!applied(update, { ...after, display_name: 'Мария' }))
  assert.ok(!applied({ expected_version: 12, username: 'masha' }, after))
})
