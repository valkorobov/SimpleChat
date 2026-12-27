export const deviceText = {
  current: 'Это устройство',
  other: 'Другие устройства',
  only: 'Других активных сессий нет.',
  lastActive: 'Последняя активность',
  login: 'Вход',
  ip: 'IP-адрес',
  region: 'Примерный регион',
  unknown: 'Неизвестно',
  browser: 'Браузер',
  ios: 'SimpleChat для iOS',
  end: 'Завершить сессию',
  endOthers: 'Завершить все остальные сессии',
  confirm: 'Завершить',
  verify: 'Мы заметили необычную активность. Чтобы завершить сессии, подтвердите свою личность ещё раз.',
  cancel: 'Отмена',
  endOneTitle: 'Завершить выбранную сессию?',
  endAllTitle: 'Завершить все остальные сессии?',
  endWeb: 'Все вкладки этого браузера в том же профиле потеряют доступ к чатам. Для продолжения потребуется новый вход.',
  endIos: 'На выбранном устройстве потребуется снова войти в аккаунт.',
  endAll: 'Вы останетесь в аккаунте только здесь. На остальных устройствах потребуется войти заново.',
  cached: 'На iPhone и iPad без связи сохранённые чаты могут оставаться доступными до 24 часов с последней проверки доступа. Когда приложение узнает о завершении сессии, оно удалит локальную копию.',
  wait: (time: string) => `Завершать другие сессии можно с ${time}. В первые 24 часа после входа их IP-адреса и регионы скрыты.`,
  limited: (time: string) => `Ограничения до ${time}`,
  expired: 'Эта сессия уже завершена.',
  denied: 'На этом устройстве пока нельзя завершать другие сессии.',
  refreshFailed: 'Список устройств не удалось обновить.',
}

const date = new Intl.DateTimeFormat('ru-RU', {
  day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit',
})
const exact = new Intl.DateTimeFormat('ru-RU', {
  day: 'numeric', month: 'long', year: 'numeric', hour: '2-digit', minute: '2-digit',
  second: '2-digit', timeZoneName: 'short',
})

export function localDate(value: string) {
  return date.format(new Date(value))
}

export function unlockTime(value: string) {
  return exact.format(new Date(value))
}
