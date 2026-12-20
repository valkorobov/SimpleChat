export const strings = {
  back: 'К чатам',
  firstMessage: 'Напишите первое сообщение',
  reload: 'Попробовать снова',
  earlier: 'Загрузить предыдущие сообщения',
  loading: 'Загружаем сообщения',
  unread: 'Новые сообщения',
  firstUnread: 'К первому непрочитанному',
  jump: 'К новым сообщениям',
  bottom: 'К последнему сообщению',
  composer: 'Сообщение',
  send: 'Отправить',
  me: 'Вы',
  sent: 'Отправлено',
  sending: 'Отправляется',
  offline: 'Не отправлено',
  failed: 'Не удалось отправить',
  uncertain: 'Проверяем отправку',
  retry: 'Повторить',
  discard: 'Убрать из очереди',
  overLimit: (extra: number) => `Уберите ${extra} ${symbols(extra)}`,
}

function symbols(n: number) {
  if (n % 100 >= 11 && n % 100 <= 14) return 'символов'
  if (n % 10 === 1) return 'символ'
  if (n % 10 >= 2 && n % 10 <= 4) return 'символа'
  return 'символов'
}

const clock = new Intl.DateTimeFormat('ru-RU', { hour: '2-digit', minute: '2-digit' })
const date = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'long' })
const fullDate = new Intl.DateTimeFormat('ru-RU', {
  day: 'numeric', month: 'long', year: 'numeric',
})

export function timeLabel(timestamp: number) {
  return clock.format(timestamp)
}

export function dayLabel(timestamp: number, today = new Date()) {
  const day = new Date(timestamp)
  if (day.toDateString() === today.toDateString()) return 'Сегодня'
  const yesterday = new Date(today)
  yesterday.setDate(today.getDate() - 1)
  if (day.toDateString() === yesterday.toDateString()) return 'Вчера'
  return (day.getFullYear() === today.getFullYear() ? date : fullDate).format(day)
}
