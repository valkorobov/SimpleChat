// Instrument a disposable Metro copy only. Never edit the app or record message text.
import { cpSync, existsSync, readFileSync, realpathSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

const dest = realpathSync(process.argv[2])
const source = realpathSync(join(import.meta.dirname, '../..'))
if (dest === source || !existsSync(join(dest, 'node_modules'))) {
  throw Error('Укажите отдельную копию клиента с установленными зависимостями')
}
for (const name of ['src', 'plugins', 'package.json', 'app.json', 'app.config.js', 'tsconfig.json']) {
  cpSync(join(source, name), join(dest, name), { recursive: true })
}
function replaceOnce(file, original, replacement) {
  const path = join(dest, 'src', file)
  const code = readFileSync(path, 'utf8')
  if (code.split(original).length !== 2) throw Error('Проверьте тестовую вставку в ' + file)
  writeFileSync(path, code.replace(original, replacement))
}
if (process.argv.includes('--cache')) {
  // Keep clock and lifecycle code intact. Pause only the synthetic ninth
  // message in the second chat after INSERT, while SQLite is in a transaction.
  replaceOnce('storage/types.ts', 'CACHE_TTL = 24 * 60 * 60 * 1000', 'CACHE_TTL = 30_000')
  const insert = 'history.snapshot_seq, checked, JSON.stringify({ ...history, forward_headers: true }, historyFields))'
  replaceOnce('storage/repository.ts', insert, `${insert}
      if (chat.chat_id.endsWith('0201') && history.snapshot_seq === '9') {
        await fetch('https://localhost:18443/fixture/cache/uncommitted', { method: 'POST' })
      }`)
  process.exit(0)
}
if (process.argv.includes('--no-glass')) {
  // Exercise the real unavailable-material path independently of the user's
  // display preferences. Keep the shipping module and native build untouched.
  replaceOnce('ui/platform.ios.tsx', 'isGlassEffectAPIAvailable()', 'false')
  if (!process.argv.includes('--measure')) process.exit(0)
}
if (process.argv.includes('--alerts')) {
  // Only for initial permission setup on a disposable simulator. Do not
  // register a token or replace the notification handler under test.
  const guard = "if (!isDevice) { setStatus('unavailable'); return }"
  replaceOnce('features/notifications/useRegistration.ts', guard, `if (!isDevice) {
      void Notifications.requestPermissionsAsync({ ios: { allowAlert: true, allowSound: false, allowBadge: false } })
      setStatus('unavailable')
      return
    }`)
  process.exit(0)
}
const dir = join(dest, 'src/features/thread')
cpSync(join(import.meta.dirname, 'probe.js'), join(dir, 'probe.js'))
function inject(file, original, replacement) {
  const path = join(dir, file)
  const code = readFileSync(path, 'utf8')
  if (code.split(original).length !== 2) throw Error('Проверьте точку замера в ' + file)
  writeFileSync(path, (code.includes("import * as probe") ? "" : "import * as probe from './probe'\n") + code.replace(original, replacement))
}
inject('index.tsx', 'onScroll={onScroll}', 'onScroll={event => { probe.scroll(); onScroll(event) }}')
inject('index.tsx', 'onScrollBeginDrag={() => {', 'onScrollBeginDrag={() => { probe.drag();')
inject('Composer.tsx', 'onChangeText={mentions.onChangeText}',
  'onChangeText={value => { probe.input(); mentions.onChangeText(value) }}')
