// node client/tests/redesign/fixtures.mjs path/to/key.pem path/to/cert.pem [--list|--thread|--media|--links|--replies|--settings|--cache]
// Loopback-only UI measurements. All identities and content are synthetic, in memory.
import { readFileSync } from 'node:fs'
import { createServer as createHttpServer } from 'node:http'
import { createServer } from 'node:https'
import { crc32, deflateSync } from 'node:zlib'
import WebSocket from 'ws'
import { settingsFixture } from './settings.mjs'

function chunk(name, data) {
  const part = Buffer.alloc(12 + data.length)
  part.writeUInt32BE(data.length)
  part.write(name, 4)
  data.copy(part, 8)
  part.writeUInt32BE(crc32(part.subarray(4, -4)), part.length - 4)
  return part
}

// A layered sunset. Generate the preview and full-resolution image independently
// at startup so image decoding on the device is the only cost during scrolling.
function artwork(width, height, backdrop) {
  const header = Buffer.alloc(13)
  header.writeUInt32BE(width)
  header.writeUInt32BE(height, 4)
  header[8] = 8
  header[9] = 2
  const pixels = Buffer.alloc(height * (1 + width * 3))
  const mix = (a, b, t) => a.map((v, i) => Math.round(v + (b[i] - v) * t))
  let offset = 0
  for (let y = 0; y < height; y++) {
    offset++ // PNG filter 0
    const v = y / height
    const sky = mix([111, 101, 193], [255, 168, 129], Math.min(v * 1.8, 1))
    const sun = mix([255, 251, 193], [255, 184, 100], v)
    const hill = mix([129, 75, 156], [238, 92, 113], v)
    const front = mix([39, 43, 111], [15, 94, 114], v)
    for (let x = 0; x < width; x++) {
      const u = x / width
      let color = (u - .66) ** 2 + ((v - .38) * height / width) ** 2 < .017 ? sun : sky
      if (v > .36 + .24 * Math.abs(u - .19)) color = hill
      if (v > .65 + Math.sin(u * 5.2) * .12) color = [55, 59, 126]
      if (v > .78 - Math.cos(u * 4.5) * .16) color = front
      if (v > .93 - .12 * u ** 2) color = [12, 41, 73]
      for (const channel of color) {
        pixels[offset++] = backdrop === undefined ? channel : Math.round(channel * .1 + backdrop * .9)
      }
    }
  }
  return Buffer.concat([Buffer.from('89504e470d0a1a0a', 'hex'), chunk('IHDR', header),
    chunk('IDAT', deflateSync(pixels)), chunk('IEND', Buffer.alloc(0))])
}

const names = [
  'Анна Соколова', 'Максим Лебедев', 'Полина Морозова', 'Илья Петров', 'Кира Орлова',
  'Михаил Сергеев', 'Алиса Романова', 'Дмитрий Волков', 'Софья Кузнецова', 'Марк Серов',
  'Вера Литвинова', 'Денис Егоров', 'Катя Смирнова', 'Артём Ковалёв', 'Нина Зайцева',
  'Лев Иванов', 'Инна Павлова', 'Арсений Титов', 'Ася Белова', 'Павел Власов',
  'Елена Грачева', 'Андрей Попов', 'Арина Ларионова', 'Вадим Калинин', 'Саша Ветрова',
  'Ваня Нестеров', 'Оля Захарова', 'Юрий Тихонов', 'Лиза Крылова', 'Сергей Белов',
]
const lines = [
  'Как насчёт прогулки в субботу?', 'С удовольствием! Давай ближе к вечеру.',
  'Встретимся у моста?', 'Я за. Как раз успею закончить дела в мастерской и забрать камеру.',
  'Отлично ☀️', 'Нашла тихое место на набережной. С террасы видно весь город, а рядом есть маленькая кофейня.',
  'Скинь адрес, пожалуйста', 'Буду через десять минут', 'До встречи!',
  'Спасибо за открытку 💚', 'А можно ещё один вариант?', 'Да, сейчас пришлю.',
  'Ты уже видел расписание выставок на май? Там открывают новый зал со старыми фотографиями города.',
  'Звучит здорово', 'Погода сегодня отличная', 'На обратном пути зайду за хлебом.',
  'Где встретимся завтра?', 'В парке у фонтана', 'Я уже в пути!', 'Всё получилось, спасибо.',
]
const id = n => '00000000-0000-4000-8000-' + String(n).padStart(12, '0')
const profile = { account_id: id(1), display_name: 'Алексей Миронов', username: 'usermobile' }
const session = { session_id: id(2), profile, access_token: 'fixture-access', refresh_token: 'fixture-refresh' }
const iso = ms => new Date(ms).toISOString()

function quote(message, group) {
  const { message_id, created_seq, updated_seq, sender_id, kind, author, text } = message
  return { message_id, created_seq, updated_seq, sender_id, kind, author: group ? author : undefined,
    text: [...text].slice(0, 160).join('') }
}

export function createFixture(tls, list = false, threadTests = false, mediaTests = false, settingsTests = false,
  linkTests = false, replyTests = false, cacheTests = false) {
  const start = Date.now()
  const repliesEnabled = replyTests || cacheTests
  const image = artwork(1536, 1024)
  const preview = artwork(480, 320)
  const photo = { asset_id: id(3), name: 'example.png', mime: 'image/png', size: image.length,
    width: 1536, height: 1024, duration: null, has_preview: true }
  const threads = names.map((title, i) => {
    const peer = { account_id: id(100 + i), display_name: title, username: 'friend' + (i + 1) }
    const chat = { kind: 'direct', chat_id: id(200 + i), membership_id: id(300 + i), title, peer,
      role: 'member', members_count: 2, description: null, avatar_id: null, pinned_at: null,
      blocked: false, blocked_by_me: false, hidden: false, archived: false, muted: i % 7 === 5,
      created_at: iso(start - 90 * 86400000) }
    const messages = []
    function append(text, mine, created_at, command, attachment) {
      const seq = String(messages.length + 1)
      const author = mine ? profile : peer
      const message = {
        chat_id: chat.chat_id, sender_id: author.account_id, author,
        message_id: id((i + 1) * 100000 + messages.length),
        client_message_id: mine ? command ?? id((i + 100) * 100000 + messages.length) : null,
        created_seq: seq, updated_seq: seq, created_at, content_version: 1,
        kind: attachment ? 'photo' : 'text', attachment, text,
        mentions: [], reactions: [], can_edit: mine, can_delete: mine,
      }
      messages.push(message)
      chat.last_event_seq = seq
      chat.last_message = { author, text: text || 'Фото', created_at, created_seq: seq,
        sender_id: author.account_id, message_id: message.message_id }
      return message
    }
    const manyUnread = list && i === 7
    // On return the visible message should be several virtualized batches
    // beyond the first 52 cells, including on a fast Release build.
    const length = i === 0 || (replyTests && i === 2) ? 88 : manyUnread ? (threadTests ? 205 : 105) : 8
    for (let j = 0; j < length; j++) {
      const back = length - j - 1
      const when = iso(start - (2 + i * (i + 8) + back * 3) * 60000)
      if (!i && back === 3) append('Как тебе новая обложка?', false, when)
      else if (!i && back === 2) append(linkTests ? 'Снимок\nhttps://localhost:18443/c.' : '', false, when, null, photo)
      else if (!i && back === 1) append('Красиво! Особенно сочетание цветов.', true, when)
      else if (!i && !back) append(linkTests ? '📍 Карта\n(https://localhost:18443/m).' : 'Тогда оставляем этот вариант?', false, when)
      else if (replyTests && i === 2 && j === 0) {
        append('Тропа через лес', false, when, null, { ...photo, asset_id: id(7), name: 'Маршрут.png' })
      } else if (list && !back && i === 2) append('Встречаемся у вокзала в восемь?', false, when)
      else if (list && !back && i === 5) append('Фото с открытия уже в альбоме', false, when)
      else append(lines[(j + i) % lines.length], !manyUnread && j % 4 < 2, when)
    }
    const unread = manyUnread ? length : i % 4 === 1 ? 2 : i % 5 === 3 ? 1 : 0
    chat.last_read_seq = String(length - unread)
    chat.unread_count = unread
    return { chat, messages, append }
  })

  // Keep the measurements fixture unchanged. The list scenario uses the local mockup photos.
  const avatars = new Map()
  const invitations = []
  let rejoin = 0
  const event = { id: 1, kind: 'login', count: 1, created_at: iso(start - 40 * 60000) }
  const settings = settingsTests && settingsFixture({ session, event, id, iso })
  const system = list ? { kind: 'system', key: 'security', last_event: event, unread_count: 1 } : null
  if (list) {
    const photo = n => readFileSync(new URL('../../../docs/redesign/photo-' + n + '.jpg', import.meta.url))
    avatars.set('/profiles/' + profile.account_id + '/avatar', photo(9))
    const chats = threads.map(t => t.chat)
    chats[0].pinned_at = iso(start - 86400000)
    for (const [i, title] of [[2, 'Выходные в горах'], [5, 'Команда студии']]) {
      Object.assign(chats[i], { kind: 'group', title, peer: null, members_count: 7 })
    }
    chats[3].title = chats[3].peer.display_name = 'Илья Александрович Петров'
    chats.at(-1).archived = true
    for (const [i, n] of [2, 3, 1, 5, 4, 8, null, 6, 7].entries()) {
      if (!n) continue
      const chat = chats[i]
      chat.avatar_id = id(400 + i)
      avatars.set((chat.peer ? '/profiles/' + chat.peer.account_id : '/chats/' + chat.chat_id) + '/avatar', photo(n))
    }
    invitations.push({ invite_id: id(500), chat_id: id(501), inviter: chats[0].peer,
      recipient: profile, expires_at: iso(start + 86400000), title: 'Книжный клуб' })
  }

  const transfer = { active: false, ready: false, puts: 0 }
  let linkRequested = false
  let lastSeen
  const group = threads[2]
  const studio = threads[5]
  const roster = [profile, group.chat.last_message.author, threads[0].chat.peer, threads[1].chat.peer]
    .map((person, i) => ({ ...person, role: ['owner', 'admin', 'member', 'member'][i], avatar_id: id(450 + i) }))
  const cover = studio.messages[6]
  const poster = threads[3].messages[6]
  const document = threads[4].messages[6]
  const contents = Buffer.from('SimpleChat · План поездки')
  // Use different extremes of luminance for the viewer. Keep the original
  // sunset and its encoding in the scrolling and memory benchmarks.
  const portrait = mediaTests ? artwork(450, 1250, 255) : undefined
  const sketch = mediaTests ? artwork(1536, 1024, 0) : undefined
  const thumbnail = mediaTests ? artwork(480, 320, 0) : undefined
  let removed = false
  if (mediaTests) {
    Object.assign(group.chat, { role: 'owner', members_count: roster.length,
      description: 'Обсуждаем маршрут, снаряжение и ночёвку у озера.' })
    avatars.set('/profiles/' + roster[1].account_id + '/avatar', avatars.get('/chats/' + group.chat.chat_id + '/avatar'))
    Object.assign(cover, { kind: 'photo', attachment: { ...photo, asset_id: id(6), name: 'Эскиз.png', size: sketch.length },
      text: 'Новый вариант обложки для выставки. ' + 'Сравним цвета на большом экране и решим, какой оставить. '.repeat(5) })
    Object.assign(poster, { kind: 'photo', text: '', attachment: {
      ...photo, asset_id: id(4), name: 'Афиша.png', width: 450, height: 1250, size: portrait.length,
    } })
    Object.assign(document, { kind: 'file', text: '', attachment: {
      asset_id: id(5), name: 'План.txt', mime: 'text/plain', size: contents.length, has_preview: false,
    } })
  }
  const uploadPath = '/uploads/' + id(701)
  let earlyRead = false
  let movingUntil = 0
  if (threadTests) {
    group.messages[3].edited_at = iso(start)
    group.messages[3].reactions = [{ emoji_id: 'fire', count: 2, mine: true }]
    group.messages[6].reactions = [{ emoji_id: 'heart', count: 3, mine: false }]
    group.chat.last_read_seq = '6'
    group.chat.unread_count = 2
  }
  let contextRequests = 0
  if (replyTests) {
    // The target photo is outside the initial 50-message page.
    group.messages.at(-1).reply_to = quote(group.messages[0], true)
    group.chat.last_read_seq = group.chat.last_event_seq
    group.chat.unread_count = 0
  }

  function arrive() {
    const { chat, append } = threads[0]
    append('Ещё одно сообщение', false, iso(Date.now()))
    chat.unread_count++
    notify({ type: 'chat.changed', chat_id: chat.chat_id, last_event_seq: chat.last_event_seq })
  }

  // Hold session, list and history responses separately. A fast network
  // must not mask a cache miss or premature read receipt.
  let connection = 'online'
  let pending = Promise.withResolvers()
  let writing
  let calls = []
  let measuring = false
  let jsonBytes = 0
  function cacheControl(action) {
    const list = 'GET /chats?include_saved=true'
    const history = calls.filter(call => /^GET \/chats\/[^/]+\/(events|messages)\b/.test(call))
    const singleDelta = (chat, after) => history.length === 1 &&
      history[0] === 'GET /chats/' + id(chat) + '/events?after=' + after
    switch (action) {
      case 'measure':
        calls = []
        measuring = true
        jsonBytes = 0
        return true
      case 'report':
        console.log('cache-report', { requests: calls.length, jsonBytes })
        measuring = false
        return true
      case 'session-only':
        return calls.length > 0 && calls.every(c => c === 'POST /sessions/refresh')
      case 'list-only':
        return calls.includes(list) && calls.every(c => [
          'POST /sessions/refresh', 'POST /sessions/ws-tickets', list,
        ].includes(c))
      case 'unchanged':
        return calls.includes(list) && history.length === 0
      case 'pending':
        return singleDelta(200, 88) && !calls.some(c => c.endsWith('/read') || c.includes('/attachment'))
      case 'delta':
        return singleDelta(200, 88)
      case 'rollback':
        return singleDelta(201, 8)
      case 'sent-once':
        return calls.filter(c => c === 'POST /chats/' + id(203) + '/messages').length === 1 &&
          threads[3].messages.at(-1).reply_to?.message_id === id(400006)
      case 'reused-preview':
        return !calls.some(c => c.includes('/attachment'))
      case 'refetched':
        return history.includes('GET /chats/' + id(200) + '/messages') &&
          calls.filter(c => c === 'GET /messages/' + id(100085) + '/attachment?variant=preview').length === 1
      case 'hold-send':
      case 'hold-refresh':
      case 'hold-list':
      case 'hold-events':
      case 'offline':
      case 'revoked':
      case 'online':
        if (action === 'hold-refresh' || action === 'offline') calls = []
        connection = action
        pending.resolve()
        pending = Promise.withResolvers()
        return true
      default: return false
    }
  }

  async function route(req, res) {
    const url = new URL(req.url, 'https://localhost:18443')
    const path = url.pathname.replace(/^\/v1/, '')
    const send = (data, status = 200) => {
      res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' })
      const payload = status === 204 ? undefined : JSON.stringify(data)
      if (measuring && payload && url.pathname.startsWith('/v1/')) jsonBytes += Buffer.byteLength(payload)
      res.end(payload)
    }
    // Safari must reach the exact local path. Trailing punctuation gives a 404.
    if (linkTests && req.method === 'GET' && ['/m', '/c'].includes(url.pathname)) {
      linkRequested = true
      const label = url.pathname === '/m' ? 'SimpleChat message' : 'SimpleChat caption'
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' })
      return res.end('<!doctype html><meta name="viewport" content="width=device-width"><p>' + label + '</p>')
    }
    if (linkTests && req.method === 'POST' && path === '/fixture/links-unopened') {
      return send(null, linkRequested ? 409 : 204)
    }
    if (linkTests && req.method === 'POST' && path === '/fixture/edit-link') {
      const { chat, messages } = threads[0]
      const last = messages.at(-1)
      chat.last_event_seq = String(messages.length + 1)
      chat.last_message.text = '📍 Карта и фото\nhttps://localhost:18443/m?v=2\nhttps://localhost:18443/c?v=2'
      Object.assign(last, { text: chat.last_message.text, content_version: 2, edited_at: iso(Date.now()),
        updated_seq: chat.last_event_seq })
      notify({ type: 'chat.changed', chat_id: chat.chat_id, last_event_seq: chat.last_event_seq })
      return send(null, 204)
    }
    // Discard the test photo without reading or storing its contents.
    if (threadTests && path === '/fixture/bytes' && req.method === 'PUT') {
      transfer.puts++
      req.resume()
      // Keep the transfer screen mounted while XCTest reads the progress value.
      if (transfer.hold) await transfer.hold.promise
      return send(null, 204)
    }
    let raw = ''
    for await (const part of req) {
      if (raw.length + part.length > 65536) return send({ code: 'too_large' }, 413)
      raw += part
    }
    const body = raw ? JSON.parse(raw) : {}
    const method = req.method
    if (cacheTests && method === 'POST' && path.startsWith('/fixture/cache/')) {
      if (path === '/fixture/cache/start-write') {
        writing = Promise.withResolvers()
        const { chat, append } = threads[1]
        append('Проверка прерванной записи', false, iso(Date.now()))
        notify({ type: 'chat.changed', chat_id: chat.chat_id, last_event_seq: chat.last_event_seq })
        await writing.promise
        return send(null, 204)
      }
      if (path === '/fixture/cache/uncommitted') {
        // XCTest kills the app after the history INSERT, before COMMIT.
        if (writing) {
          writing.resolve()
          writing = undefined
          await pending.promise
        }
        return send(null, 204)
      }
      const ok = cacheControl(path.slice('/fixture/cache/'.length))
      if (!ok) console.error('Unexpected cache fixture requests', path, calls)
      return send(null, ok ? 204 : 409)
    }
    if (cacheTests && url.pathname.startsWith('/v1/')) {
      calls.push(method + ' ' + path + url.search)
      console.log(connection, calls.at(-1))
      if (measuring && path === '/sessions/refresh') await new Promise(resolve => setTimeout(resolve, 4000))
      if ((connection === 'hold-refresh' && path === '/sessions/refresh') ||
        (connection === 'hold-list' && path === '/chats') ||
        (connection === 'hold-events' && path.endsWith('/events'))) await pending.promise
      if (connection === 'offline') return send({ code: 'unavailable' }, 503)
      if (connection === 'revoked') return send({ code: 'invalid_session' }, 401)
    }
    if (path === '/presence') return send({ server_time: iso(Date.now()), items: lastSeen === undefined ? [] : [
      { chat_id: threads[1].chat.chat_id, online: lastSeen === null, last_seen_at: lastSeen },
    ] })
    if (settings) {
      const reply = await settings(method, path, body)
      if (reply) return send(...reply)
    }
    if (mediaTests) {
      if (method === 'POST' && path.startsWith('/fixture/')) {
        switch (path.slice(9)) {
          case 'demote':
          case 'restore':
            removed = false
            group.chat.role = roster[0].role = path.endsWith('demote') ? 'member' : 'owner'
            roster[1].role = group.chat.role === 'member' ? 'owner' : 'admin'
            break
          case 'kick': removed = true; break
          default: break
        }
        if (['/fixture/demote', '/fixture/restore', '/fixture/kick'].includes(path)) {
          notify({ type: 'user.changed' })
          return send(null, 204)
        }
      }
      if (path === '/profiles/by-username/friend4') return send(threads[3].chat.peer)
      if (path === '/messages/' + document.message_id + '/attachment') {
        if (!req.headers.authorization) return send({ code: 'not_found' }, 404)
        res.writeHead(200, { 'Content-Type': 'text/plain', 'Cache-Control': 'no-store' })
        return res.end(contents)
      }
      const vertical = path === '/messages/' + poster.message_id + '/attachment'
      if (vertical || path === '/messages/' + cover.message_id + '/attachment') {
        if ((!vertical && removed) || !req.headers.authorization) return send({ code: 'not_found' }, 404)
        res.writeHead(200, { 'Content-Type': 'image/png', 'Cache-Control': 'no-store' })
        if (vertical) return res.end(portrait)
        return res.end(url.searchParams.get('variant') === 'preview' ? thumbnail : sketch)
      }
    }
    if (threadTests) {
      const check = condition => send(null, condition ? 204 : 409)
      if (replyTests && method === 'POST' && path === '/fixture/reply-sent') {
        const { messages } = threads[0]
        return check(messages.length === 89 && messages.at(-1).reply_to?.message_id === messages[87].message_id)
      }
      if (replyTests && method === 'POST' && path === '/fixture/reply-context') {
        return check(contextRequests === 1)
      }
      if (replyTests && method === 'POST' && path === '/fixture/reply-photo-sent') {
        const { messages } = group
        return check(messages.length === 89 && messages.at(-1).reply_to?.message_id === messages[0].message_id)
      }
      if (method === 'POST' && path.startsWith('/fixture/presence-')) {
        const ages = { online: null, seconds: 23, minutes: 22 * 60, hours: 5 * 3600, days: 2 * 86400, hidden: undefined }
        const state = path.slice('/fixture/presence-'.length)
        if (!Object.hasOwn(ages, state)) return send(null, 404)
        lastSeen = ages[state] == null ? ages[state] : iso(Date.now() - ages[state] * 1000)
        notify({ type: 'presence.changed' })
        return send(null, 204)
      }
      if (method === 'POST' && path.startsWith('/fixture/')) {
        switch (path.slice(9)) {
          case 'typing-start':
          case 'typing-stop':
            notify({ type: 'typing', chat_id: threads[1].chat.chat_id, source: id(990), active: path.endsWith('start') })
            return send(null, 204)
          case 'arrive': arrive(); return send(null, 204)
          case 'receipt-pair': {
            const { chat, append } = threads[1]
            append('Встретимся у моста?', true, iso(Date.now()))
            append('Буду в семь', true, iso(Date.now()))
            notify({ type: 'chat.changed', chat_id: chat.chat_id, last_event_seq: chat.last_event_seq })
            return send(null, 204)
          }
          case 'receipt-first':
          case 'receipt-both': {
            const { chat, messages } = threads[1]
            const last = messages.at(path.endsWith('first') ? -2 : -1)
            chat.read_receipts = [{ after_seq: '0', through_seq: last.created_seq }]
            notify({ type: 'user.changed' })
            return send(null, 204)
          }
          case 'during-pop':
            earlyRead = false
            movingUntil = Date.now() + 1500
            setTimeout(arrive, 650)
            return send(null, 204)
          case 'unread': return check(threads[0].chat.unread_count === 1)
          case 'read': return check(threads[0].chat.unread_count === 0 && !earlyRead)
          case 'hold-transfer':
            transfer.hold = Promise.withResolvers()
            return send(null, 204)
          case 'release-transfer':
            transfer.hold?.resolve()
            delete transfer.hold
            return send(null, 204)
          case 'finish':
            transfer.ready = true
            return check(transfer.active && transfer.puts === 1)
        }
      }
      if (path === '/uploads' && method === 'POST') {
        Object.assign(transfer, { active: true, ready: false })
        return send({ upload_id: id(701), asset_id: id(702), headers: {},
          put_url: 'https://localhost:18443/fixture/bytes' }, 201)
      }
      if (path === uploadPath && method === 'DELETE') {
        transfer.active = false
        return send(null, 204)
      }
      if (path === uploadPath || path === uploadPath + '/complete') {
        if (!transfer.active) return send({ code: 'upload_missing' }, 404)
        return send({ status: transfer.ready ? 'ready' : 'processing' })
      }
    }
    if (url.pathname === '/metrics' && method === 'POST') {
      console.log(JSON.stringify(body))
      return send(null, 204)
    }
    // Simulate missing the leave event: the same group returns with a new membership.
    if (list && path === '/fixture/rejoin' && method === 'POST') {
      const { chat } = threads[2]
      chat.membership_id = id(600 + ++rejoin)
      chat.title = 'Выходные в горах · ' + rejoin
      notify({ type: 'user.changed' })
      return send(null, 204)
    }
    if (path === '/sessions' && method === 'POST') {
      if (body.login?.toLowerCase() !== 'usermobile' || body.password !== 'local-qa-test-only')
        return send({ code: 'invalid_credentials' }, 401)
      return send(session)
    }
    if (path === '/sessions/refresh' || path === '/sessions/current') return send(session)
    if (path === '/sessions/ws-tickets') return send({ ticket: 'fixture-ticket' })
    if (path === '/sessions') return send({ server_time: iso(Date.now()), items: [
      { session_id: session.session_id, client: 'ios', os: 'iOS', version: '1.0', is_current: true,
        device_name: 'iPhone', created_at: iso(start), last_user_activity_at: iso(Date.now()) },
    ] })
    if (path.startsWith('/sessions/') && method === 'DELETE') return send(null, 204)
    if (path === '/me') return send(profile)
    if (path === '/factors') return send({ keys: [], password_enabled: true, totp_enabled: false,
      restricted_until: null, codes_ready: false })
    if (path === '/approvals') return send({ required: false, requests: [] })
    if (path === '/approvals/review') return send(null)
    if (path === '/recovery') return send({ contacts: [], trusted_for: [], requests: [], votes: [], remaining: 0 })
    if (path === '/security/events') return send({
      items: list ? [{ ...event, important: true, session_id: session.session_id, os: 'iOS', version: '1.0',
        device_name: 'iPhone', ip: null, region: null }] : [],
      unread_count: system?.unread_count ?? 0, last_read_id: system?.unread_count === 0 ? 1 : 0, next_before: null,
    })
    if (system && path === '/security/read' && method === 'PUT') {
      console.log(method, path, body.event_id)
      if (body.event_id !== event.id) return send({ code: 'invalid_event' }, 400)
      system.unread_count = 0
      return send(null, 204)
    }
    if (path === '/notifications/device') return send(null, 204)
    if (path === '/group-invites') return send({ items: invitations })
    if (['/blocks', '/sticker-packs'].includes(path)) return send({ items: [] })
    if (path === '/chats') {
      const items = threads.filter(t => !removed || t !== studio).map(t => t.chat)
      if (list) items.sort((a, b) => (b.pinned_at ?? '').localeCompare(a.pinned_at ?? ''))
      return send({ items, own_avatar_id: list ? id(499) : null, system,
        capabilities: repliesEnabled ? { replies: true } : undefined })
    }
    if (avatars.has(path)) {
      res.writeHead(200, { 'Content-Type': 'image/jpeg', 'Cache-Control': 'no-store' })
      return res.end(avatars.get(path))
    }
    if (path === '/messages/' + threads[0].messages[85].message_id + '/attachment' ||
      (replyTests && path === '/messages/' + group.messages[0].message_id + '/attachment')) {
      res.writeHead(200, { 'Content-Type': 'image/png', 'Cache-Control': 'no-store' })
      return res.end(url.searchParams.get('variant') === 'preview' ? preview : image)
    }
    const [, scope, chatId, action, messageId, subaction] = path.split('/')
    const thread = scope === 'chats' && threads.find(t => t.chat.chat_id === chatId)
    if (!thread) return send({ code: 'not_found' }, 404)
    const { chat, messages, append } = thread
    const { membership_id, last_event_seq } = chat
    if (action === 'members' && chat.kind === 'group') {
      if (mediaTests && thread === group) return send({ items: roster, invites: [] })
      const items = [{ ...profile, role: 'member' }, { ...chat.last_message.author, role: 'owner' }]
      // Similar handles and identical names must remain distinguishable in the composer.
      if (threadTests && thread === group) items.push({ ...items[1], account_id: id(132), username: 'friend33', role: 'member' })
      return send({ items, invites: [] })
    }
    if (list && ['read', 'messages', 'preferences'].includes(action)) {
      console.log(method, chatId, action, body.last_read_seq ?? '')
    }
    if (action === 'read') {
      if (method === 'PUT') {
        if (threadTests && thread === threads[0] && Date.now() < movingUntil) earlyRead = true
        chat.last_read_seq = String(Math.max(+chat.last_read_seq, Math.min(+body.last_read_seq, messages.length)))
        chat.unread_count = messages.filter(m => +m.created_seq > +chat.last_read_seq && m.sender_id !== profile.account_id).length
      }
      return send({ membership_id, last_event_seq, last_read_seq: chat.last_read_seq, unread_count: chat.unread_count })
    }
    if (action === 'messages' && method === 'GET') {
      if (repliesEnabled && subaction === 'context') {
        const index = messages.findIndex(message => message.message_id === messageId)
        if (index < 0) return send({ code: 'message_not_found' }, 404)
        if (thread === group && index === 0) contextRequests++
        return send({ membership_id, snapshot_seq: last_event_seq,
          items: messages.slice(Math.max(0, index - 20), index + 21),
          has_before: index > 20, has_after: index + 21 < messages.length })
      }
      const end = url.searchParams.has('before') ? Number(url.searchParams.get('before')) - 1 : messages.length
      return send({ membership_id, snapshot_seq: last_event_seq, has_more: end > 50,
        items: messages.slice(Math.max(0, end - 50), end) })
    }
    if (action === 'messages' && method === 'POST' && body.kind === 'text') {
      const prior = messages.find(m => m.client_message_id === body.client_message_id)
      if (prior) return send(prior)
      const target = repliesEnabled && body.reply_to_message_id
        ? messages.find(message => message.message_id === body.reply_to_message_id) : undefined
      if (repliesEnabled && body.reply_to_message_id && !target) return send({ code: 'message_not_found' }, 404)
      const message = append(body.text, true, iso(Date.now()), body.client_message_id)
      if (body.mentions) message.mentions = body.mentions
      if (target) message.reply_to = quote(target, chat.kind === 'group')
      // Commit on the server and let XCTest kill the client before its receipt.
      if (cacheTests && connection === 'hold-send') await pending.promise
      send(message, 201)
      notify({ type: 'chat.changed', chat_id: chatId, last_event_seq: chat.last_event_seq })
      return
    }
    if (action === 'events') {
      if (linkTests && thread === threads[0] && Number(url.searchParams.get('after')) === messages.length
        && Number(last_event_seq) > messages.length) {
        const last = messages.at(-1)
        return send({ membership_id, last_event_seq, next_after: last_event_seq, has_more: false, messages: [last],
          events: [{ seq: last_event_seq, entity_id: last.message_id, kind: 'message.edited' }] })
      }
      const delta = messages.slice(Number(url.searchParams.get('after')))
      return send({ membership_id, last_event_seq, next_after: last_event_seq, has_more: false, messages: delta,
        events: delta.map(m => ({ seq: m.created_seq, entity_id: m.message_id, kind: 'message.created' })) })
    }
    if (action === 'preferences' && method === 'PATCH') {
      if (req.headers['x-membership-id'] !== membership_id) return send({ code: 'not_member' }, 403)
      for (const key of ['archived', 'hidden', 'muted']) if (key in body) chat[key] = !!body[key]
      if ('pinned' in body) chat.pinned_at = body.pinned ? iso(Date.now()) : null
      if (chat.archived || chat.hidden) chat.pinned_at = null
      notify({ type: 'user.changed' })
      return send(null, 204)
    }
    return send({ code: 'not_found' }, 404)
  }

  const handle = (req, res) => {
    route(req, res).catch(() => { res.writeHead(400); res.end() })
  }
  const server = tls ? createServer(tls, handle) : createHttpServer(handle)
  const sockets = new WebSocket.Server({ server, path: '/v1/events', maxPayload: 4096 })
  sockets.on('connection', (socket, request) => {
    const typing = new URL(request.url, 'https://localhost').searchParams.get('typing') === '1'
    socket.on('error', () => socket.terminate())
    socket.once('message', () => {
      socket.send(JSON.stringify({ v: 1, type: 'ready', presence: true, ...(typing && { typing: true }) }))
      const timer = setInterval(() => {
        if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ v: 1, type: 'ping' }))
      }, 10000)
      socket.once('close', () => clearInterval(timer))
    })
  })
  function notify(change) {
    for (const socket of sockets.clients) {
      if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ v: 1, ...change }))
    }
  }
  return server
}

if (import.meta.main) {
  const [, , key, cert] = process.argv
  if (!key || !cert) throw new Error('Usage: node fixtures.mjs <key.pem> <cert.pem>')
  const settingsTests = process.argv.includes('--settings')
  const linkTests = process.argv.includes('--links')
  const replyTests = process.argv.includes('--replies')
  const mediaTests = settingsTests || linkTests || replyTests || process.argv.includes('--media')
  const cacheTests = process.argv.includes('--cache')
  const threadTests = cacheTests || mediaTests || process.argv.includes('--thread')
  createFixture({ key: readFileSync(key), cert: readFileSync(cert) }, threadTests || process.argv.includes('--list'),
    threadTests, mediaTests, settingsTests, linkTests, replyTests, cacheTests)
    .listen(18443, '127.0.0.1', () => console.log('UI fixture listening on https://localhost:18443'))
}
