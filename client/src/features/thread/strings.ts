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
  readOnly: 'Только чтение',
  send: 'Отправить',
  me: 'Вы',
  menu: 'Меню сообщения',
  reply: 'Ответить',
  cancelReply: 'Отменить ответ',
  removeQuote: 'Убрать цитату',
  sendWithoutReply: 'Отправить без цитаты',
  replyDeleted: 'Не отправлено. Исходное сообщение удалено',
  jumpToReply: (author: string, text: string) => ['Перейти к сообщению', author, text].join(', '),
  backToReply: 'Вернуться к ответу',
  findingOriginal: 'Ищем исходное сообщение',
  contextFailed: 'Не удалось загрузить сообщение',
  copy: 'Скопировать',
  linkFailed: 'Не удалось открыть ссылку. Скопируйте адрес и откройте его в браузере.',
  copyFailed: 'Нет доступа к буферу обмена. Выделите текст сообщения и скопируйте вручную.',
  nativeCopyFailed: 'Не удалось скопировать сообщение. Повторите попытку.',
  deleteHint: 'Текст, вложение и реакции исчезнут у всех участников. Восстановить сообщение нельзя.',
  edited: 'Изменено',
  edit: 'Изменить',
  editor: 'Текст сообщения',
  save: 'Сохранить',
  conflict: 'Сообщение изменено на другом устройстве',
  replace: 'Сохранить мою версию',
  current: 'Сейчас в чате',
  draft: 'Ваша версия',
  saveToSaved: 'В Избранное',
  deleteSaved: 'Удалить из Избранного',
  savedHint: 'Запись исчезнет на всех ваших устройствах. Оригинал и другие копии останутся.',
  savedEmpty: 'Отправляйте сюда заметки, ссылки и файлы или пересылайте сообщения из других чатов.',
  deleteForAll: 'Удалить для всех',
  remove: 'Удалить',
  confirm: 'Удалить сообщение для всех?',
  deleted: 'Сообщение удалено',
  unavailable: 'Сообщение недоступно',
  mention: (username: string) => 'Упомянуть @' + username,
  mentionPicker: 'Участники группы',
  expandMentions: 'Развернуть список участников',
  expandStickers: 'Развернуть стикеры',
  loadingMembers: 'Загружаем участников группы',
  mentionsFailed: 'Не удалось загрузить участников группы.',
  noMembers: 'В группе нет участников с таким именем. Проверьте имя после @.',
  invalidMentions: 'Состав группы или имя изменились. Выберите участника снова.',
  reaction: (emoji: string, mine: boolean) => (mine ? 'Снять реакцию ' : 'Поставить реакцию ') + emoji,
  reactionFailed: 'Не удалось изменить реакцию. Повторите попытку.',
  sent: 'Отправлено',
  read: 'Прочитано',
  readInGroup: 'Прочитано хотя бы одним участником',
  sending: 'Отправляется',
  offline: 'Не отправлено',
  failed: 'Не удалось отправить',
  uncertain: 'Проверяем отправку',
  retry: 'Повторить',
  discard: 'Убрать из очереди',
  overLimit: (extra: number) => `Уберите ${extra} ${symbols(extra)}`,
}

export const emoji: Record<string, string> = {
  like: '👍', heart: '❤️', laugh: '😂', wow: '😮', sad: '😢', fire: '🔥', clap: '👏', thanks: '🙏',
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
