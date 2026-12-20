export const onlineLabel = 'Онлайн'

const units = [
  { ms: 86_400_000, forms: ['сутки', 'суток', 'суток'], short: 'сут.' },
  { ms: 3_600_000, forms: ['час', 'часа', 'часов'], short: 'ч' },
  { ms: 60_000, forms: ['минуту', 'минуты', 'минут'], short: 'мин' },
  { ms: 1000, forms: ['секунду', 'секунды', 'секунд'], short: 'с' },
]

function form(count: number) {
  if (count % 100 >= 11 && count % 100 <= 14) return 2
  if (count % 10 === 1) return 0
  return count % 10 >= 2 && count % 10 <= 4 ? 1 : 2
}

export function lastSeenLabel(elapsed: number) {
  const age = Math.max(0, Math.floor(elapsed))
  const unit = units.find(({ ms }) => ms <= age)
  if (!unit) return { full: 'Был в сети только что', compact: 'Был в сети только что', next: 1000 - age }
  const count = Math.floor(age / unit.ms)
  const label = (name: string) => `Был в сети ${count} ${name} назад`
  return { full: label(unit.forms[form(count)]), compact: label(unit.short), next: unit.ms - age % unit.ms }
}
