export type MessagePart =
  | { kind: 'text'; text: string }
  | { kind: 'mention'; text: string; accountId?: string }
  | { kind: 'link'; text: string; href: string }

const opening = '([{（【'
const closing = ')]}）】'
const quotes = '"\'«»“”„‘’‹›'
const terminal = quotes + '.,;:!?…。，、；：！？'

// Keep matched brackets, including the ones around an IPv6 host. An outer
// closing bracket or punctuation counts only if followed by more URL text.
function addressEnd(token: string, start: number) {
  const depth = new Array<number>(opening.length).fill(0)
  let end = start
  for (let i = start; i < token.length; i++) {
    const char = token[i]
    const left = opening.indexOf(char)
    if (left >= 0) depth[left]++
    const right = closing.indexOf(char)
    if (right >= 0) {
      if (!depth[right]) continue
      depth[right]--
    }
    if (!terminal.includes(char)) end = i + 1
  }
  return end
}

function destination(value: string) {
  // URL() repairs extra slashes, backslashes and empty userinfo. Check the
  // original authority before normalization, allowing @ in a path or query.
  const authority = /^https?:\/\/([^/?#]+)/i.exec(value)?.[1]
  if (!authority || /[@%]/.test(authority) || /[\\<>"\x00-\x1f\x7f\u200b\u202a-\u202e\u2066-\u2069]/.test(value)
    || /%(?![0-9a-f]{2})/i.test(value)) return
  try {
    const url = new URL(value)
    if (url.username || url.password || !url.hostname || url.port === '0') return
    const host = url.hostname.replace(/\.$/, '')
    // Avoid turning shorthand, decimal or octal hostnames into unexpected IPs.
    if (/^(?:\d+\.){3}\d+$/.test(host) && authority.split(':')[0] !== host) return
    if (!host.startsWith('[') && (host.length > 253 ||
      host.split('.').some(label => !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i.test(label)))) return
    return url.href
  } catch {
    return
  }
}

export function messageParts(text: string, mentions: readonly { start: number; end: number; account_id?: string }[] = []): MessagePart[] {
  if (!mentions.length && !/https?:\/\//i.test(text)) return text ? [{ kind: 'text', text }] : []

  // Server mention offsets count code points. Regex indices and slice use UTF-16.
  const offsets = [0]
  if (mentions.length) for (const point of text) offsets.push(offsets[offsets.length - 1] + point.length)
  const parts: MessagePart[] = []
  let cursor = 0
  let next = 0
  function emit(start: number, part: MessagePart) {
    if (start > cursor) parts.push({ kind: 'text', text: text.slice(cursor, start) })
    parts.push(part)
    cursor = start + part.text.length
  }

  // Keep pasted HTML literal, including whitespace inside attributes and
  // between paired tags. Only whole whitespace-delimited words can be links.
  const tokens = /<([a-z][\w-]*)(?:\s[^>]*)?>[\s\S]*?<\/\1\s*>|<[a-z!/?][^>]*>?|[^\s<]+/gi
  let match
  while ((match = tokens.exec(text))) {
    while (next < mentions.length && offsets[mentions[next].start] < tokens.lastIndex) {
      const { start, end, account_id } = mentions[next++]
      const from = offsets[start]
      const to = offsets[end]
      if (from >= cursor && to > from) emit(from, {
        kind: 'mention', text: text.slice(from, to), ...(account_id && { accountId: account_id }),
      })
    }
    // A mention inside a word must never turn a prefix of it into a link.
    if (cursor > match.index || text[tokens.lastIndex] === '<' ||
      (match.index > 0 && !/\s/.test(text[match.index - 1]))) continue
    const token = match[0]
    let start = 0
    while (start < token.length && (opening.includes(token[start]) || quotes.includes(token[start]))) start++
    if (!/^https?:\/\//i.test(token.slice(start))) continue
    const label = token.slice(start, addressEnd(token, start))
    const href = destination(label)
    if (href) emit(match.index + start, { kind: 'link', text: label, href })
  }
  if (cursor < text.length) parts.push({ kind: 'text', text: text.slice(cursor) })
  return parts
}
