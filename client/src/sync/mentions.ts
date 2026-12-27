import type { Message, Profile } from '../api/chat'

export type Mention = NonNullable<Message['mentions']>[number]
export type Draft = { text: string; mentions?: Mention[] }
export type Suggestion = { start: number; end: number; query: string }

const nameCharacter = (char?: string) => !!char && /^[a-zA-Z0-9_]$/.test(char)

// A username can change hands between launches. Both the exact code-point
// range and the account originally selected must still match the roster.
export function currentMentions(draft: Draft, members: Pick<Profile, 'account_id' | 'username'>[]) {
  const names = new Map(members.map(member => [member.account_id, member.username]))
  const points = [...draft.text]
  let end = 0
  return (draft.mentions ?? []).filter(mention => {
    const name = names.get(mention.account_id)
    if (!name || mention.start < end || mention.end > points.length || nameCharacter(points[mention.start - 1]) ||
        nameCharacter(points[mention.end]) || points.slice(mention.start, mention.end).join('') !== '@' + name) return false
    end = mention.end
    return true
  })
}

// Server offsets count Unicode code points in LF-normalized text. An edit that
// touches a linked name turns it into plain text, never an implicit new mention.
export function changeDraft(draft: Draft, value: string): Draft {
  const text = value.replace(/\r\n?/g, '\n')
  if (text === draft.text) return draft
  if (!draft.mentions?.length) return { text }
  const before = [...draft.text]
  const after = [...text]
  const diff = after.length - before.length
  let start = 0
  while (start < before.length && before[start] === after[start]) start++
  let end = before.length
  while (end > start && end + diff > start && before[end - 1] === after[end + diff - 1]) end--
  const mentions: Mention[] = []
  for (const mention of draft.mentions) {
    if (mention.start < end && mention.end > start) continue
    const shift = mention.start >= end ? diff : 0
    const next = { ...mention, start: mention.start + shift, end: mention.end + shift }
    if (!nameCharacter(after[next.start - 1]) && !nameCharacter(after[next.end])) mentions.push(next)
  }
  return { text, mentions }
}

export function suggestionAt(draft: Draft, utf16: number): Suggestion | undefined {
  const prefix = draft.text.slice(0, utf16)
  const match = /(?:^|[^a-zA-Z0-9_@])@([a-zA-Z0-9_]{0,32})$/.exec(prefix)
  if (!match) return
  const query = match[1]
  const cursor = [...prefix].length
  const start = cursor - query.length - 1
  if (draft.mentions?.some(mention => mention.start === start)) return
  const rest = /^[a-zA-Z0-9_]*/.exec(draft.text.slice(utf16))![0]
  return { start, end: cursor + rest.length, query: query.toLowerCase() }
}

export function insertMention(draft: Draft, range: Suggestion, person: Profile) {
  const points = [...draft.text]
  const name = '@' + person.username
  const prefix = points.slice(0, range.start).join('') + name
  const tail = points.slice(range.end).join('')
  const gap = tail ? '' : ' '
  const updated = changeDraft(draft, prefix + gap + tail)
  const mention = { account_id: person.account_id, start: range.start, end: range.start + name.length }
  const mentions = [...(updated.mentions ?? []), mention].sort((a, b) => a.start - b.start)
  return { draft: { text: updated.text, mentions }, cursor: prefix.length + gap.length }
}
