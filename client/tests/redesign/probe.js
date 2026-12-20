// Only runs in the isolated copy created by instrument.mjs.
function report(metric, samples) {
  if (!samples.length) return
  const ms = samples.map(t => Math.round(t * 10) / 10)
  fetch('https://localhost:18443/metrics', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ metric, ms }),
  }).catch(console.warn)
}

let active = false, previous, lastScroll, frames = []
function tick() {
  const now = performance.now()
  if (now - lastScroll > 120) {
    active = false
    report('scroll', frames)
    return
  }
  if (previous !== undefined) frames.push(now - previous)
  previous = now
  requestAnimationFrame(tick)
}

export function drag() {
  lastScroll = performance.now()
  if (active) return
  previous = undefined
  frames = []
  active = true
  requestAnimationFrame(tick)
}

export function scroll() { lastScroll = performance.now() }

let idle, timings = []
export function input() {
  const start = performance.now()
  requestAnimationFrame(() => {
    timings.push(performance.now() - start)
    clearTimeout(idle)
    idle = setTimeout(() => report('input', timings.splice(0)), 700)
  })
}
