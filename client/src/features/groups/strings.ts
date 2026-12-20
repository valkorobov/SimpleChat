import { ApiError } from '../../api/transport/http.ts'
import { ru } from '../../ui/strings.ts'

export const groups = {
  people(count: number) {
    const last = count % 10
    const suffix = count % 100 >= 11 && count % 100 <= 14 ? 'участников'
      : last === 1 ? 'участник' : last >= 2 && last <= 4 ? 'участника' : 'участников'
    return count + ' ' + suffix
  },
  chatInfo: 'Сведения о чате', createGroup: 'Создать группу', editGroup: 'Изменить группу',
  invite: 'Пригласить участника', inviteAction: 'Пригласить',
  incoming: 'Приглашения в группы', blocked: 'Заблокированные пользователи',
  title: 'Название группы', description: 'Описание', create: 'Создать', save: 'Сохранить',
  about: 'До 200 участников. После создания вы сможете пригласить людей по публичному имени.',
  noSending: 'Отправка недоступна', accessLost: 'У вас больше нет доступа к группе',
  pin: 'Закрепить', unpin: 'Открепить', pinned: 'Закреплено',
  mute: 'Отключить уведомления', unmute: 'Включить уведомления', muted: 'Уведомления отключены',
  soundOff: 'Без звука', soundOn: 'Со звуком', unarchive: 'Из архива',
  archive: 'Архив', toArchive: 'В архив', restore: 'Вернуть из архива', hide: 'Скрыть диалог',
  archiveEmpty: 'В архиве пока нет чатов',
  hideHint: 'История сохранится. Диалог вернётся, когда вы откроете его через поиск или получите сообщение.',
  block: 'Заблокировать', unblock: 'Разблокировать', unblocked: 'Нет заблокированных пользователей',
  blockHint: 'Личные сообщения и приглашения в группы между вами станут недоступны. История сохранится.',
  history: 'После вступления участник увидит всю историю группы, включая файлы.',
  accept: 'Вступить', decline: 'Отклонить', revoke: 'Отозвать приглашение',
  pending: 'Ожидают ответа', empty: 'Нет активных приглашений',
  from: (name: string, username: string) => `Приглашение от ${name} (@${username})`,
  expires: (iso: string) => 'До ' + new Date(iso).toLocaleString('ru-RU', {
    day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit',
  }),
  owner: 'Владелец', admin: 'Администратор', member: 'Участник',
  memberLabel: (name: string) => 'Участник @' + name,
  assign: 'Назначить администратором', demote: 'Снять права администратора',
  transfer: 'Передать владение', successor: 'Чтобы выйти из группы, выберите участника и передайте ему владение.',
  transferHint: (name: string) => `Передать группу @${name}? Вы останетесь администратором.`,
  remove: 'Исключить из группы', removeAction: 'Исключить',
  removeHint: (name: string) => `Исключить @${name}? Для возвращения понадобится новое приглашение.`,
  leave: 'Покинуть группу', leaveHint: 'Вы потеряете доступ к переписке и файлам. Чтобы вернуться, понадобится новое приглашение.',
  close: 'Закрыть группу', closeHint: 'История группы станет недоступна. Все приглашения будут отозваны.',
  cancel: 'Отмена', notMember: 'Пользователь больше не состоит в группе.',
  noRights: 'Недостаточно прав для этого действия.', full: 'В группе уже 200 участников',
  alreadyMember: 'Пользователь уже состоит в группе.', unavailable: 'Приглашение больше недоступно.',
  blockedAction: 'Действие недоступно из-за блокировки.', invalid: 'Проверьте введённые данные.',
  loadFailed: 'Не удалось обновить данные.', failed: 'Не удалось выполнить действие. Попробуйте ещё раз.',
}

export function groupError(error: unknown) {
  if (!(error instanceof ApiError)) return groups.failed
  switch (error.code) {
    case 'blocked': return groups.blockedAction
    case 'group_full': return groups.full
    case 'already_member': return groups.alreadyMember
    case 'owner_required': return groups.successor
    case 'invite_not_found': return groups.unavailable
    case 'stale_membership': return groups.accessLost
  }
  switch (error.status) {
    case 0: return ru.network
    case 403: return groups.noRights
    case 422: return groups.invalid
    case 429: return ru.slowDown
    default: return groups.failed
  }
}
