// Serve only the module-worker runtime, together with its notices. No CDN
// or remote model request is needed when a user enables the effect.
import { copyFileSync, mkdirSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const from = dirname(fileURLToPath(import.meta.resolve('@mediapipe/tasks-vision')))
const to = 'public/call-effects/runtime'
mkdirSync(to, { recursive: true })
for (const name of ['LICENSE', 'NOTICE', 'vision_bundle.mjs', 'wasm/vision_wasm_module_internal.js',
  'wasm/vision_wasm_module_internal.wasm']) {
  copyFileSync(join(from, name), join(to, name.split('/').pop()))
}
