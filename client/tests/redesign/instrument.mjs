// Instrument a disposable Metro copy only. Never edit the app or record message text.
import { cpSync, existsSync, readFileSync, realpathSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

const dest = realpathSync(process.argv[2])
const source = realpathSync(join(import.meta.dirname, '../..'))
if (dest === source || !existsSync(join(dest, 'node_modules'))) {
  throw Error('Укажите отдельную копию клиента с установленными зависимостями')
}
for (const name of ['src', 'package.json', 'app.json', 'app.config.js', 'tsconfig.json']) {
  cpSync(join(source, name), join(dest, name), { recursive: true })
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
