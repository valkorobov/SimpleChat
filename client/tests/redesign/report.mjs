// node report.mjs my-run [my-run-api.log]
// node report.mjs --series first second third
import { readFileSync } from 'node:fs'

const [, , name, ...args] = process.argv
const series = name === '--series'
const runs = series ? args : [name]
if (!name || !runs.length || (!series && args.length > 1)) {
  throw Error('Укажите имя прогона и при наличии лог сервера или --series и имена прогонов')
}
const lines = path => readFileSync(path, 'utf8').trim().split('\n')
function stats(values) {
  if (!values.length) throw Error('Нет замеров')
  values.sort((a, b) => a - b)
  const percentile = n => values[Math.ceil(values.length * n / 100) - 1]
  return { n: values.length, median: percentile(50), p95: percentile(95), max: values.at(-1) }
}

if (series || args[0]) {
  const events = runs.flatMap(run => {
    const file = series ? run + '-api.log' : args[0]
    const rows = lines(file).filter(line => line.startsWith('{"metric":')).map(line => JSON.parse(line))
    if (series && (rows.filter(row => row.metric === 'scroll').length !== 6 ||
        rows.filter(row => row.metric === 'input').flatMap(row => row.ms).length !== 11 ||
        rows.filter(row => row.metric === 'keyboard').flatMap(row => row.ms).length !== 1)) {
      throw Error(`Проверьте ${file}. Нужны шесть свайпов, 11 событий ввода и один показ клавиатуры`)
    }
    return rows
  })
  for (const metric of ['scroll', 'input', 'keyboard']) {
    const groups = events.filter(row => row.metric === metric)
    if (metric === 'keyboard' && !groups.length) continue // Original stage 1 logs predate this measurement.
    const ms = groups.flatMap(row => row.ms)
    console.log(metric, groups.length, 'groups', stats(ms),
      ...(metric === 'scroll' ? ['>25 ms', ms.filter(n => n > 25).length] : []))
  }
}

function memory(run) {
  const rss = lines(run + '.rss').map(line => line.split(/\s+/).map(Number))
  const medians = {}
  for (const line of lines(run + '.log')) {
    const match = line.match(/^rss-(before|open|after(?:-\d+)?) ([\d.]+)/)
    if (!match) continue
    const start = Math.ceil(Number(match[2]))
    const window = rss.filter(([ts, , kb]) => ts >= start && ts < start + 2 && kb)
    const result = stats(window.map(([, , kb]) => Math.round(kb / 102.4) / 10))
    if (!series) console.log(match[1], 'MiB', result)
    medians[match[1]] = result.median
  }
  if (series && !['before', 'open', 'after'].every(key => key in medians)) {
    throw Error(`Пропущено окно измерения памяти в ${run}.log`)
  }
  return medians
}

// Weight each run equally even when the sampler caught a different number
// of process readings. Subtract paired samples before taking the median.
const samples = runs.map(memory)
if (series) {
  for (const key of ['before', 'open', 'after']) {
    console.log(key, 'MiB', stats(samples.map(row => row[key])).median)
  }
  console.log('after - before MiB', stats(samples.map(row => +(row.after - row.before).toFixed(1))).median)
}
