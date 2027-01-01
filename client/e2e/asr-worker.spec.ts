import { expect, test } from '@playwright/test'
import { buildSync } from 'esbuild'
import { createReadStream, readFileSync } from 'node:fs'
import { createServer } from 'node:http'

// Supply a short synthetic Russian voice fixture. The isolated origin never
// serves this file. Only public, pre-built TinyASR assets are reachable.
const voice = process.env.SIMPLECHAT_E2E_ASR_CLIP
test('TinyASR runs in a worker, reuses weights, rejects corruption and never uploads PCM', async ({ page }) => {
  test.skip(!voice, 'Requires local TinyASR assets and a synthetic M4A')
  const clip = readFileSync(voice!, 'base64')
  const adapter = buildSync({
    entryPoints: ['src/platform/transcription.web.ts'], bundle: true, format: 'esm', write: false,
  }).outputFiles[0].text
  const assets = ['/asr-worker.js', '/asr/engine.wasm', '/asr/model.tzf.gz', '/asr/vad.onnx.gz']
  const requests: string[] = []
  let corrupt = true
  const server = createServer((req, res) => {
    const url = req.url ?? ''
    res.setHeader('Cache-Control', 'no-store')
    if (url === '/') {
      res.setHeader('Content-Type', 'text/html')
      return res.end('<title>Local transcription</title>')
    }
    if (url === '/adapter.js') {
      res.setHeader('Content-Type', 'text/javascript')
      return res.end(adapter)
    }
    if (url === '/favicon.ico') return res.writeHead(204).end()
    requests.push(req.method + ' ' + url)
    if (!assets.includes(url)) return res.writeHead(404).end()
    if (url === '/asr-worker.js') res.setHeader('Content-Type', 'text/javascript')
    if (corrupt && url === '/asr/model.tzf.gz') {
      // Alter only MTIME in the header. The model still decompresses and runs
      // if the digest check is accidentally removed.
      const gzip = readFileSync('public' + url)
      gzip[4] ^= 1
      return res.end(gzip)
    }
    createReadStream('public' + url).on('error', () => res.destroy()).pipe(res)
  })
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve))
  try {
    const address = server.address()
    if (!address || typeof address === 'string') throw Error('Missing local server')
    await page.goto('http://127.0.0.1:' + address.port)
    const run = () => page.evaluate(async data => {
      // Exercise the runtime regardless of the core count of the CI runner.
      Object.defineProperty(navigator, 'hardwareConcurrency', { value: 8, configurable: true })
      Object.defineProperty(navigator, 'deviceMemory', { value: 8, configurable: true })
      const url = '/adapter.js'
      const api: typeof import('../src/platform/transcription.web') = await import(url)
      const bytes = Uint8Array.from(atob(data), c => c.charCodeAt(0))
      const clip = await new OfflineAudioContext(1, 1, 16000).decodeAudioData(bytes.buffer.slice(0))
      const result = await api.recognizeLocal(bytes.buffer, clip.duration, new AbortController().signal)
        .catch(() => undefined)
      return result !== undefined && /[а-яё]/i.test(result)
    }, clip)
    expect(await run()).toBe(false)
    expect(requests).toEqual(assets.slice(0, 3).map(path => 'GET ' + path))
    corrupt = false
    requests.length = 0
    expect(await run()).toBe(true)
    expect(await run()).toBe(true)
    expect(requests).toEqual(assets.map(path => 'GET ' + path))
  } finally {
    server.closeAllConnections()
    server.close()
  }
})
