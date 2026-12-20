import type { SecurityEvent } from '../../api/security'

export const security = {
  title: 'SimpleChat Security',
  subtitle: 'Системный чат',
  readOnly: 'Только для чтения',
  devices: 'Проверить устройства',
  journal: 'Открыть журнал',
  history: 'События за последние 90 дней',
  earlier: 'Более ранние события',
  empty: 'В журнале пока нет записей',
  newEvents: 'Новые события', noAlerts: 'Важных событий пока нет',
  unavailable: 'Запись больше недоступна',
  unknown: 'Неизвестно',
  ip: 'IP-адрес',
  region: 'Примерный регион',
  os: 'Операционная система',
  version: 'Версия',
  bottom: 'К последнему событию',
  details: 'Открыть запись журнала',
}

export function titleFor(event: Pick<SecurityEvent, 'kind' | 'count'>) {
  switch (event.kind) {
    case 'login': return 'Новый вход'
    case 'registration': return 'Регистрация'
    case 'login_failed': return event.count > 1 ? `Неудачные попытки входа · ${event.count}` : 'Неудачная попытка входа'
    case 'logout': return 'Выход из аккаунта'
    case 'session_revoked': return 'Сессия завершена удалённо'
    case 'refresh_reuse': return 'Сессия остановлена для защиты аккаунта'
    default: return 'Событие безопасности'
  }
}

export function explanationFor(event: SecurityEvent) {
  switch (event.kind) {
    case 'login': return 'Если вы не узнаёте устройство, проверьте список сессий и завершите незнакомые.'
    case 'login_failed': return 'Войти в аккаунт не удалось. Доступ к переписке не предоставлен.'
    case 'session_revoked': return 'Доступ к аккаунту с этого устройства закрыт по запросу с другого устройства.'
    case 'refresh_reuse': return 'Сервер отклонил повторный запрос со старым токеном и закрыл эту сессию.'
  }
}

const date = new Intl.DateTimeFormat('ru-RU', {
  day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit',
})

export function when(event: SecurityEvent) {
  return date.format(Date.parse(event.created_at))
}
