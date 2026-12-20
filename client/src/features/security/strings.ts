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
    case 'factors_changed': return 'Изменены способы входа'
    case 'recovery_changed': return 'Изменены настройки восстановления'
    case 'recovery_started': return 'Создана заявка на восстановление'
    case 'recovery_waiting': return 'Началось ожидание восстановления'
    case 'recovery_cancelled': return 'Восстановление отменено'
    case 'recovery_completed': return 'Доступ восстановлен'
    case 'recovery_invite': return 'Приглашение стать доверенным контактом'
    case 'approval_requested': return 'Запрошено подтверждение устройства'
    case 'approval_granted': return 'Устройство подтверждено'
    case 'approval_rejected': return 'Запрос отклонён'
    case 'approval_changed': return 'Изменено подтверждение входа'
    case 'emergency': return 'Запущена экстренная защита'
    case 'emergency_completed': return 'Проверка безопасности завершена'
    case 'suspicious': return 'Обнаружена подозрительная активность'
    default: return 'Событие безопасности'
  }
}

export function explanationFor(event: SecurityEvent) {
  switch (event.kind) {
    case 'login': return 'Если вы не узнаёте устройство, проверьте список сессий и завершите незнакомые.'
    case 'login_failed': return 'Войти в аккаунт не удалось. Доступ к переписке не предоставлен.'
    case 'session_revoked': return 'Доступ к аккаунту с этого устройства закрыт по запросу с другого устройства.'
    case 'refresh_reuse': return 'Сервер отклонил повторный запрос со старым токеном и закрыл эту сессию.'
    case 'factors_changed': return 'Проверьте список ключей доступа и подключённые способы входа в разделе «Безопасность».'
    case 'recovery_started':
    case 'recovery_waiting': return 'Если заявку создали не вы, отмените её в разделе «Восстановление доступа».'
    case 'recovery_invite': return 'В разделе «Восстановление доступа» можно принять или отклонить приглашение.'
    case 'approval_requested': return 'Отклоните незнакомый запрос. Подтверждайте только свои устройства после сверки контрольной фразы.'
    case 'emergency': return 'Другие сессии завершены. Проверьте способы входа и восстановления доступа.'
    case 'suspicious': return 'Проверьте список устройств и настройки безопасности. Если вы не узнаёте действия, запустите экстренную защиту.'
  }
}

const date = new Intl.DateTimeFormat('ru-RU', {
  day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit',
})

export function when(event: SecurityEvent) {
  return date.format(Date.parse(event.created_at))
}
