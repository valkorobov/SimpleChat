// One private, single-threaded WASM instance per active tab. The only network
// operations fetch these public assets on first use, never any user data.
const modelHash = '958637b6342deec87e18c991a19368440772367447c94f438f2d05c27f0515cf'
const vadHash = '4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13'
const modelSize = 38257705
const vadSize = 2204103
const limit = 65536

async function read(stream, target) {
  const reader = stream.getReader()
  let length = 0
  for (;;) {
    const { done, value } = await reader.read()
    if (done) return length
    if (length + value.length > target.length) {
      await reader.cancel()
      throw Error('Oversized asset')
    }
    target.set(value, length)
    length += value.length
  }
}

async function asset(name, capacity) {
  const response = await fetch('/asr/' + name, {
    mode: 'same-origin', credentials: 'omit', redirect: 'error', referrerPolicy: 'no-referrer',
  })
  if (!response.ok || !response.body) throw Error('Missing asset')
  const destination = new Uint8Array(capacity)
  return destination.subarray(0, await read(response.body, destination))
}

async function weights(api, name, compressedSize, size, hash) {
  const gzip = await asset(name, compressedSize)
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', gzip))
  if (Array.from(digest, b => b.toString(16).padStart(2, '0')).join('') !== hash) {
    throw Error('Invalid weights')
  }
  const ptr = api.sc_alloc(size)
  if (!ptr) throw Error('Out of memory')
  const stream = new Blob([gzip]).stream().pipeThrough(new DecompressionStream('gzip'))
  // Decompress directly into the WASM heap. No second 38 MB weight buffer.
  const length = await read(stream, new Uint8Array(api.memory.buffer, ptr, size))
  if (length !== size) throw Error('Invalid weights size')
  return ptr
}

async function load() {
  const module = await WebAssembly.instantiate(await asset('engine.wasm', 4 * 1024 ** 2))
  const api = module.instance.exports
  const model = await weights(api, 'model.tzf.gz', 33390946, modelSize, modelHash)
  const vad = await weights(api, 'vad.onnx.gz', 1936861, vadSize, vadHash)
  const engine = api.sc_load(model, modelSize, vad, vadSize)
  if (!engine) throw Error('Model unavailable')
  api.sc_free(model, modelSize)
  api.sc_free(vad, vadSize)
  return { api, engine }
}

function transcribe({ api, engine }, pcm) {
  const input = api.sc_alloc(pcm.byteLength)
  const output = api.sc_alloc(limit)
  if (!input || !output) throw Error('Out of memory')
  new Float32Array(api.memory.buffer, input, pcm.length).set(pcm)
  pcm.fill(0)
  const length = api.sc_run(engine, input, pcm.length, output, limit)
  if (length < 0 || length > limit) throw Error('Recognition failed')
  // Calls may grow memory and invalidate every previous typed view.
  const bytes = new Uint8Array(api.memory.buffer, output, length)
  const text = new TextDecoder('utf-8', { fatal: true }).decode(bytes)
  new Uint8Array(api.memory.buffer, input, pcm.byteLength).fill(0)
  bytes.fill(0)
  api.sc_free(input, pcm.byteLength)
  api.sc_free(output, limit)
  return text.trim()
}

let loaded
self.onmessage = async ({ data }) => {
  try {
    if (!(data instanceof Float32Array) || data.length < 16000 || data.length > 301 * 16000) {
      throw Error('Invalid input')
    }
    if (!loaded) {
      loaded = await load()
      self.postMessage(true)
    }
    self.postMessage(transcribe(loaded, data))
  } catch {
    // Drop the instance on any trap or partial load. Never report audio or
    // exception details to the application or browser logs.
    self.postMessage(null)
    self.close()
  }
}
