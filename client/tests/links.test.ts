import assert from 'node:assert/strict'
import test from 'node:test'
import { messageParts } from '../src/features/thread/links.ts'
import { profileIntent, profilePath } from '../src/platform/profilePath.ts'
import { invitation, registrationLinks } from '../src/platform/invitePath.ts'

test('only an exact HTTPS invite on the associated site can open a registration', () => {
  const site = 'https://chat.example.org'
  const id = 'a55baf01-e818-4bc4-a8c7-989fdf3be035'
  const path = '/invite/' + id
  assert.deepEqual(invitation(site + path, site), { id, origin: site })
  assert.deepEqual(invitation(site + path + '/', site), { id, origin: site })
  for (const prefix of ['', 'simplechat:', 'http://chat.example.org', site + ':4040',
    site + '.other', site + '@example.org', site + '/redirect']) {
    assert.equal(invitation(prefix + path, site), undefined)
  }
  for (const value of ['/invite/foo', '/invite/' + id.slice(1), path + '/other', path + '?code=private',
    path + '#private', '/invite/%2f' + id, '/invites/' + id]) {
    assert.equal(invitation(site + value, site), undefined)
  }
  assert.equal(invitation(site + path), undefined)
  assert.equal(invitation('http://chat.test' + path, 'http://chat.test'), undefined)
})

test('login receives only the latest public ID and discards it on cancellation or sign-in', () => {
  const origin = 'https://chat.example.org'
  const first = { id: crypto.randomUUID(), origin }
  const next = { id: crypto.randomUUID(), origin }
  registrationLinks.set(first)
  assert.equal(registrationLinks.current(), first)
  const updates: unknown[] = []
  const stop = registrationLinks.subscribe(() => updates.push(registrationLinks.current()))
  registrationLinks.set(next)
  registrationLinks.set()
  stop()
  assert.deepEqual(updates, [next, undefined])
  assert.equal(registrationLinks.current(), undefined)
})

test('profile links accept one handle on the associated server and never forward a redirect', () => {
  const site = 'https://chat.example.org'
  assert.equal(profileIntent(site + '/@Nina_9', site), '/@nina_9')
  assert.equal(profilePath('/@Nina_9/'), 'nina_9')
  for (const path of ['/@n', '/@@nina', '/@nina/friend', '/@nina%2F', '/@нина', '/@nina?url=https://x']) {
    assert.equal(profilePath(path), undefined)
    assert.equal(profileIntent(site + path, site), '/')
  }
  for (const origin of [site + '.other', 'http://chat.example.org', site + '@example.org', 'simplechat://']) {
    assert.equal(profileIntent(origin + '/@nina', site), '/')
  }
  assert.equal(profileIntent('/chats/1234', site), '/chats/1234')
  assert.equal(profileIntent('simplechat://chats?profile=other', site), '/')
  assert.equal(profileIntent('https://other.example.org/%40other', site), '/')
})

function links(text: string) {
  const parts = messageParts(text)
  assert.equal(parts.map(part => part.text).join(''), text)
  return parts.filter(part => part.kind === 'link')
}

test('mention offsets count Unicode code points and a wrapped URL keeps its inner parentheses', () => {
  const text = '📍 @anya, смотри (https://example.org/a_(b)).'
  assert.deepEqual(messageParts(text, [{ start: 2, end: 7 }]), [
    { kind: 'text', text: '📍 ' },
    { kind: 'mention', text: '@anya' },
    { kind: 'text', text: ', смотри (' },
    { kind: 'link', text: 'https://example.org/a_(b)', href: 'https://example.org/a_(b)' },
    { kind: 'text', text: ').' },
  ])
})

test('multiple addresses preserve spelling, Unicode, whitespace and punctuation around links', () => {
  const first = 'HTTPS://Пример.рф:443/путь?x=1&y=2#часть'
  const second = 'http://[::1]:8080/array[3]/(a_(b))'
  const third = 'https://a.test/p/@me?email=a@b.test&tag=%23x'
  const text = '🎵 «' + first + '»,\n[' + second + '];\t“' + third + '”…'
  assert.deepEqual(links(text), [
    { kind: 'link', text: first, href: new URL(first).href },
    { kind: 'link', text: second, href: second },
    { kind: 'link', text: third, href: third },
  ])
  for (const tail of ['?!', '...', '.)', '!»', '”:', '。', '）', '”»…']) {
    assert.deepEqual(links('https://a.test' + tail), [
      { kind: 'link', text: 'https://a.test', href: 'https://a.test/' },
    ])
  }
})

test('a linked mention never leaves a clickable URL fragment on either side', () => {
  for (const prefix of ['https://trusted.test', 'https://a.test/', 'https://a.test/?x=', '']) {
    const text = '📍 ' + prefix + '@anya.https://other.test @boris https://ok.test'
    const start = 2 + prefix.length
    const boris = start + '@anya.https://other.test '.length
    const parts = messageParts(text, [{ start, end: start + 5 }, { start: boris, end: boris + 6 }])
    assert.deepEqual(parts.filter(p => p.kind === 'mention').map(p => p.text), ['@anya', '@boris'])
    assert.deepEqual(parts.filter(p => p.kind === 'link').map(p => p.text), ['https://ok.test'])
    assert.equal(parts.map(part => part.text).join(''), text)
  }
  const url = 'https://trusted.test@anya.example'
  assert.equal(messageParts(url, [{ start: 20, end: 25 }]).some(p => p.kind === 'link'), false)
})

test('invalid addresses and credentials remain literal, including inputs normalized away by URL()', () => {
  for (const text of [
    'https://', 'http:///path', 'https:////example.org', 'https://?host', 'https://#fragment',
    'https://example.org:65536/', 'https://example.org:0/', 'https://example.org:bad/path', 'https://[:::]',
    'https://.bad.test', 'https://bad..test', 'https://-bad.test', 'https://999.1.1.1',
    'http://127.1', 'https://0x7f.0.0.1', 'https://2130706433',
    'https://user:pass@host.test', 'https://user@host.test', 'http://:@host.test', 'http://@host.test',
    'https://host.test\\@other.test', 'https://host.test/%xx', 'https://host.test/a\u202eb',
    'http://\u0000example.test', 'https://a.test/path<bad>', 'https://a.test/"bad"suffix',
  ]) assert.deepEqual(messageParts(text), [{ kind: 'text', text }], text)
})

test('only explicit HTTP(S) addresses at a token boundary count, never markup or embedded schemes', () => {
  const text = [
    'example.test', 'www.example.test', '//example.test', 'ftp://example.test', 'mailto:a@example.test',
    'javascript:https://a.test', 'data:text/plain,https://a.test', 'prefixhttps://a.test',
    'мояhttps://a.test', 'x(https://a.test)', 'a="https://a.test"', '<https://a.test>',
    '<a href="https://a.test">https://b.test</a>', '<img src = "https://c.test" />',
    '<a href = "https://a.test" > https://b.test </a>', 'html:<A href= "https://c.test" > https://d.test </a>',
  ].join(' ')
  assert.deepEqual(messageParts(text), [{ kind: 'text', text }])
  assert.deepEqual(links(text + ' https://ok.test').map(p => p.text), ['https://ok.test'])
})

test('plain text, mention-only messages and long links round-trip without trimming', () => {
  assert.deepEqual(messageParts(''), [])
  assert.deepEqual(messageParts(' @anya\n', [{ start: 1, end: 6 }]), [
    { kind: 'text', text: ' ' }, { kind: 'mention', text: '@anya' }, { kind: 'text', text: '\n' },
  ])
  const long = 'https://a.test/' + 'a'.repeat(4000)
  assert.equal(links(long + '...')[0].text, long)
})
