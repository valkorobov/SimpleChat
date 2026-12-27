export const ru = {
  unread: (count: number) => `Непрочитанных: ${count}`,
  title: 'SimpleChat', chats: 'Чаты', write: 'Новый чат', settings: 'Настройки', profile: 'Профиль',
  loadingChats: 'Загружаем чаты', thread: 'Переписка',
  hideSidebar: 'Скрыть список чатов', showSidebar: 'Показать список чатов',
  toThread: 'Перейти к переписке', toComposer: 'Перейти к вводу сообщения', chatActions: 'Действия с чатом',
  devices: 'Устройства', journal: 'Журнал безопасности', event: 'Запись журнала',
  factors: 'Безопасность', recovery: 'Восстановление доступа',
  emergency: 'Экстренная защита', notifications: 'Уведомления', storage: 'Данные и память',
  serviceInvites: 'Приглашения в SimpleChat',
  backSettings: 'К настройкам',
  theme: 'Оформление', system: 'Системная', dark: 'Тёмная', light: 'Светлая',
  logout: 'Выйти из аккаунта', logoutFailed: 'Не удалось выйти. Проверьте соединение и повторите попытку.',
  tryAgain: 'Попробовать снова', close: 'Закрыть', back: 'К чатам', you: 'Вы',
  unsaved: 'Выйти без сохранения изменений?', keepEditing: 'Продолжить правку', discard: 'Выйти без сохранения',
  offline: 'Подключитесь к сети, чтобы открыть чаты',
  urlMissing: 'Введите HTTPS-адрес сервера без пути, например https://chat.example.com.',
  secureStorage: 'Не удалось получить доступ к связке ключей iOS. Разблокируйте устройство и повторите попытку.',
  iosConnection: 'Не удалось подключиться. Проверьте адрес сервера, соединение и доверие к сертификату в iOS.',
  searchTab: 'Поиск', chatSearch: 'Поиск чатов', clearSearch: 'Очистить поиск', noMatches: 'Чатов не найдено',
  searchPlaceholder: 'Название или @username',
  searchHint: 'Проверьте название чата или имя собеседника.',
  search: 'Поиск по имени', find: 'Найти', username: '@username', open: 'Открыть чат',
  searchInfo: 'Введите точное публичное имя собеседника.',
  invalidName: 'Введите от 4 до 32 символов. Подойдут латинские буквы, цифры и знак подчёркивания. В начале можно добавить @.',
  missing: 'Пользователь не найден. Проверьте имя целиком, включая цифры и подчёркивания.',
  self: 'Это ваш профиль. Введите имя собеседника.',
  profileLoading: 'Загружаем профиль',
  profileOffline: 'Для открытия профиля подключитесь к сети.',
  nameUnavailable: 'Имя недоступно.',
  ownerChanged: 'У этого имени другой владелец. Проверьте профиль перед подтверждением.',
  profileUnavailable: 'Не удалось загрузить профиль. Попробуйте ещё раз.',
  network: 'Нет связи с сервером. Попробуйте ещё раз.',
  slowDown: 'Слишком много попыток. Попробуйте чуть позже.',
  choose: 'Выберите чат', noChats: 'Здесь появятся ваши чаты',
  start: 'Чтобы начать разговор, найдите собеседника по публичному имени.',
  findPerson: 'Найти собеседника',
  noAccess: 'Чат недоступен', noMessages: 'Пока нет сообщений', yesterday: 'Вчера',
  dialog: 'Личные сообщения', loading: 'Загрузка',
}
export function localTime(iso: string) {
  const d = new Date(iso)
  const today = new Date()
  if (today.toDateString() === d.toDateString()) {
    return d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })
  }
  today.setDate(today.getDate() - 1)
  if (today.toDateString() === d.toDateString()) return ru.yesterday
  return d.toLocaleDateString('ru-RU', { day: 'numeric', month: 'short' })
}
