// Disposable isolated test fixture. It has no SimpleChat data or credentials.
import http from 'node:http'
import { createHmac, randomUUID } from 'node:crypto'

const {
  SIMPLECHAT_LIVEKIT_KEY: key,
  SIMPLECHAT_LIVEKIT_SECRET: secret,
  SIMPLECHAT_SFU_SECRET: auth,
} = process.env
const seats = new Map()
const outages = new Set()
const encoded = (value) => Buffer.from(JSON.stringify(value)).toString('base64url')

function sign(room, identity, screen) {
  const now = Math.floor(Date.now() / 1000)
  const claims = {
    iss: key,
    sub: identity,
    nbf: now - 1,
    exp: now + 90,
    video: {
      room,
      roomJoin: true,
      canPublish: true,
      canSubscribe: true,
      canPublishData: false,
      canPublishSources: screen ? ['microphone', 'camera', 'screen_share'] : ['microphone', 'camera'],
    },
  }
  const unsigned = encoded({ alg: 'HS256', typ: 'JWT' }) + '.' + encoded(claims)
  return unsigned + '.' + createHmac('sha256', secret).update(unsigned).digest('base64url')
}

http
  .createServer(async (req, res) => {
    function reply(code, body = {}) {
      res.writeHead(code, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' })
      res.end(JSON.stringify(body))
    }
    try {
      if (req.method === 'GET' && req.url === '/') {
        res.writeHead(200, { 'Content-Type': 'text/html' })
        return res.end('<!doctype html><title>Local LiveKit benchmark</title>')
      }
      if (req.headers.origin || req.method !== 'POST') return reply(403)
      let raw = ''
      for await (const chunk of req) raw += chunk
      if (req.url === '/internal/group-calls/webhook') return reply(200)
      const { room, identity, screen = false } = JSON.parse(raw)
      if (!/^sc-[0-9a-f-]{36}$/.test(room)) return reply(400)
      if (req.url === '/internal/group-calls/admit') {
        if (req.headers.authorization !== 'Bearer ' + auth) return reply(401)
        if (outages.has(room)) return reply(503)
        const seat = seats.get(identity)
        return reply(200, { allowed: seat?.room === room && (!screen || seat.screen) })
      }
      if ('http://' + req.headers.host !== process.env.SIMPLECHAT_WEB_ORIGIN) return reply(403)
      if (req.url === '/outage') {
        outages.add(room)
        return reply(200)
      }
      if (req.url === '/token') {
        const id = randomUUID()
        seats.set(id, { room, screen })
        return reply(200, { identity: id, token: sign(room, id, screen) })
      }
      if (req.url === '/revoke') {
        seats.delete(identity)
        return reply(200)
      }
      return reply(404)
    } catch {
      reply(400)
    }
  })
  .listen(8000, '0.0.0.0')
