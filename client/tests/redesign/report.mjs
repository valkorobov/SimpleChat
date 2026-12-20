// node report.mjs my-run my-run-fixture.log
import { readFileSync } from 'node:fs'

const [, , run, fixture] = process.argv
const lines = path => readFileSync(path, 'utf8').trim().split('\n')
function stats(values) {
  if (!values.length) throw Error('Нет замеров')
  values.sort((a, b) => a - b)
  const percentile = n => values[Math.ceil(values.length * n / 100) - 1]
  return { n: values.length, median: percentile(50), p95: percentile(95), max: values.at(-1) }
}
if (fixture) {
  const series = lines(fixture).filter(line => line.startsWith('{"metric":')).map(line => JSON.parse(line))
  for (const name of ['scroll', 'input']) {
    const groups = series.filter(item => item.metric === name)
    const ms = groups.flatMap(item => item.ms)
    console.log(name, groups.length, 'groups', stats(ms), '>25 ms', ms.filter(n => n > 25).length)
  }
}

const rss = lines(run + '.rss').map(line => line.split(/\s+/).map(Number))
for (const line of lines(run + '.log')) {
  const match = line.match(/^rss-(before|open|after(?:-\d+)?) ([\d.]+)/)
  if (!match) continue
  const start = Math.ceil(Number(match[2]))
  const window = rss.filter(([ts, , kb]) => ts >= start && ts < start + 2 && kb)
  console.log(match[1], 'MiB', stats(window.map(([, , kb]) => Math.round(kb / 102.4) / 10)))
}
