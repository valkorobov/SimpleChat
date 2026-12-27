import assert from 'node:assert/strict'
import test from 'node:test'
import { changeDraft, currentMentions, insertMention, suggestionAt } from '../src/sync/mentions.ts'
import { messageParts } from '../src/features/thread/links.ts'
import { Outbox } from '../src/sync/outbox.ts'
import { ReactionQueue } from '../src/sync/reactions.ts'

test('unchanged links survive a rename and new links use the current owner only', () => {
  const old = { start: 0, end: 5, account_id: 'prior' }
  const next = { start: 6, end: 11, account_id: 'current' }
  const members = [{ account_id: next.account_id, username: 'nina' }]
  const prior = { text: '@nina', mentions: [old] }
  const edit = { text: '@nina @nina @nina', mentions: [old, next] }
  assert.deepEqual(currentMentions(edit, members, prior), [old, next])
  assert.deepEqual(currentMentions(edit, members), [next])
  assert.deepEqual(currentMentions({ ...edit, mentions: [old, { ...next, account_id: 'prior' }] }, members, prior), [old])
  assert.deepEqual(messageParts(edit.text, edit.mentions), [
    { kind: 'mention', text: '@nina', accountId: 'prior' }, { kind: 'text', text: ' ' },
    { kind: 'mention', text: '@nina', accountId: 'current' }, { kind: 'text', text: ' @nina' },
  ])
})

const user = { account_id: 'a', display_name: 'Алиса', username: 'alice' }

test('mention selection uses a UTF-16 caret but stores code point offsets after LF normalization', () => {
  const draft = changeDraft({ text: '' }, '🧑‍🍳\r\nПривет, @al')
  const range = suggestionAt(draft, draft.text.length)
  assert.ok(range)
  assert.equal(range.query, 'al')
  const next = insertMention(draft, range, user)
  assert.equal(next.draft.text, '🧑‍🍳\nПривет, @alice ')
  assert.deepEqual(next.draft.mentions, [{ account_id: 'a', start: 12, end: 18 }])
  assert.equal(next.cursor, next.draft.text.length)
  assert.equal(suggestionAt(next.draft, next.cursor - 1), undefined)
  assert.equal(suggestionAt({ text: 'a@example' }, 9), undefined)
})

test('editing a mention never silently changes identity, other linked names keep their account', () => {
  const linked = { text: '@alice и @boris', mentions: [
    { account_id: 'a', start: 0, end: 6 }, { account_id: 'b', start: 9, end: 15 },
  ] }
  const prefix = changeDraft(linked, '🎸 ' + linked.text)
  assert.deepEqual(prefix.mentions, [
    { account_id: 'a', start: 2, end: 8 }, { account_id: 'b', start: 11, end: 17 },
  ])
  const edited = changeDraft(prefix, '🎸 @alissa и @boris')
  assert.deepEqual(edited.mentions, [{ account_id: 'b', start: 12, end: 18 }])
  assert.deepEqual(changeDraft(edited, edited.text + '_1').mentions, [])
  assert.equal(suggestionAt(edited, 8)?.query, 'alis')
  const chosen = insertMention(edited, suggestionAt(edited, 8)!, user)
  assert.equal(chosen.draft.text, prefix.text)
  assert.deepEqual(chosen.draft.mentions, prefix.mentions)
})

test('a retry sends the original mention even after a later draft targets someone else', () => {
  const owner = { accountId: 'owner', sessionId: 'device' }
  const outbox = new Outbox(owner)
  const mentions = [{ account_id: 'a', start: 0, end: 6 }]
  outbox.enqueue({ text: '@alice', mentions, id: 'm', chatId: 'c', membershipId: 'g' }, true)
  mentions[0].account_id = 'b'
  outbox.failed('m', true)
  const [retry] = outbox.reconcile({ ...owner, chatId: 'c', membershipId: 'g', canSend: true }, [])
  assert.deepEqual(retry.mentions, [{ account_id: 'a', start: 0, end: 6 }])
})

test('quick reaction toggles serialize on one emoji, and the final intent survives a lost response', async () => {
  const requests: string[] = []
  const queue = new ReactionQueue()
  const gate = Promise.withResolvers<void>()
  const first = queue.toggle('m/like', false, async add => {
    requests.push('like:' + add)
    await gate.promise
    throw new Error('lost')
  })
  const second = queue.toggle('m/like', false, async add => { requests.push('like:' + add) })
  await queue.toggle('m/fire', true, async add => { requests.push('fire:' + add) })
  assert.deepEqual(requests, ['like:true', 'fire:false'])
  gate.resolve()
  await assert.rejects(first, /lost/)
  await second
  assert.deepEqual(requests, ['like:true', 'fire:false', 'like:false'])
})
