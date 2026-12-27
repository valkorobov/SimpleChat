import type { InviteAuditEntry } from '../../api/serviceInvites'
import { ApiError } from '../../api/transport'
import { ru } from '../../ui/strings'

export const date = (iso: string) => new Date(iso).toLocaleString('ru-RU', {
  day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit',
})

export const s = {
  grants: 'Права и квоты', audit: 'История действий', admin: 'Управление', history: 'История приглашений',
  issue: 'Создать приглашение', submit: 'Выпустить', done: 'Готово', confirm: 'Подтвердить отзыв',
  pause: 'Приостановить выпуск новых приглашений', resume: 'Возобновить выпуск',
  pauseAction: 'Приостановить', resumeAction: 'Возобновить',
  confirmPause: 'Никто, включая администраторов, не сможет создавать приглашения. Ранее выданные ссылки продолжат работать.',
  confirmResume: 'Администраторы и пользователи со свободными местами снова смогут создавать приглашения.',
  paused: 'Выпуск новых приглашений приостановлен. Действующие ссылки можно использовать или отозвать.',
  exhausted: 'Свободных мест нет. Можно отозвать действующие приглашения и вернуть неиспользованные места.',
  count: 'Количество мест', days: 'Срок в днях', until: (iso: string) => 'Действует до ' + date(iso),
  available: (n: number, total: number) => 'Свободно ' + n + ' из ' + total,
  reserved: (n: number) => 'В резерве ' + n, used: (n: number) => 'Использовано ' + n,
  after: (n: number) => 'После выпуска останется мест — ' + n + '.',
  badNumber: 'Введите целое число от 1 до 2 147 483 647.', badDays: 'Введите число дней от 1 до 365.',
  noSpace: 'Недостаточно свободных мест. Уменьшите количество или отзовите одну из действующих ссылок.',
  inviteNote: 'Приглашение даёт возможность зарегистрироваться в SimpleChat. Доступ к группам предоставляется отдельно.',
  issued: 'Приглашение создано', link: 'Скопировать ссылку', code: 'Скопировать код',
  codeNote: 'Передайте ссылку и код отдельно. После закрытия этого экрана код нельзя будет посмотреть снова.',
  copiedLink: 'Ссылка скопирована', copiedCode: 'Код скопирован', copyFailed: 'Выделите текст и скопируйте вручную.',
  lost: 'Сервер не подтвердил выпуск. Проверьте, появилось ли приглашение в истории.',
  reconcile: 'Проверить выпуск',
  missing: 'Приглашение пока не найдено. Проверьте ещё раз перед новым выпуском.',
  found: 'Приглашение создано, но код потерян. Чтобы получить новый код, отзовите это приглашение и создайте другое.',
  check: 'Проверить ещё раз', more: 'Показать ещё', empty: 'Пока нет записей',
  historyLabel: (id: string) => 'Приглашение ' + id.slice(0, 8),
  status: { active: 'Действует', expired: 'Истекло', exhausted: 'Исчерпано', revoked: 'Отозвано' },
  filters: { all: 'Все', active: 'Действующие', expired: 'Истёкшие', exhausted: 'Исчерпанные', revoked: 'Отозванные' },
  revoke: 'Отозвать приглашение', activation: 'Активации', author: 'Автор', clear: 'Показать всех',
  redeemed: (used: number, max: number) => 'Активаций ' + used + ' из ' + max,
  revokeNote: (free: number) => 'Код перестанет работать. Освободится мест — ' + free + '. Созданные аккаунты сохранятся.',
  username: 'Имя для поиска', limit: 'Лимит мест', give: 'Выдать право', change: 'Сохранить лимит',
  granted: 'Право выдано', updated: 'Лимит изменён', removed: 'Право отозвано', remove: 'Отозвать право',
  inactive: 'Право приглашать отключено',
  revokeGrant: (count: number) => 'Действующих приглашений будет отозвано — ' + count + '. Созданные аккаунты сохранятся. При повторной выдаче права потраченные места останутся использованными.',
  minLimit: (min: number) => 'Введите целое число от ' + min + ' до 2 147 483 647. Учтите использованные и зарезервированные места.',
  grantNote: 'Лимит учитывает все регистрации и места в действующих приглашениях. Автоматического пополнения нет.',
  changed: 'Настройки изменились. Проверьте актуальные значения и подтвердите действие ещё раз.',
  changedName: 'Имя изменилось. Найдите пользователя ещё раз.',
  invitationList: (name: string) => 'Приглашения @' + name,
  notAllowed: 'Недостаточно прав для этого действия.', offline: 'Для управления приглашениями подключитесь к сети.',
  failure: 'Не удалось выполнить действие. Проверьте историю и попробуйте ещё раз.',
  purposes: { all: 'Все', issued: 'Выпуск', revoked: 'Отзыв', grant_changed: 'Права', policy_changed: 'Пауза и возобновление' },
  by: 'Кто изменил', target: 'Чьи приглашения', system: 'Система',
}

export function inviteError(reason: unknown) {
  if (reason instanceof ApiError) {
    if (reason.status === 403) return s.notAllowed
    if (reason.status === 429) return ru.slowDown
    if (reason.status === 0) return ru.network
    switch (reason.code) {
      case 'invite_quota_exceeded': return s.noSpace
      case 'invite_issuance_paused': return s.paused
      case 'invite_target_changed': return ru.ownerChanged
      case 'invite_quota_too_low':
      case 'invite_conflict': return s.changed
      case 'profile_not_found': return ru.missing
    }
  }
  return s.failure
}

export function auditText({ action, details: d }: InviteAuditEntry) {
  switch (action) {
    case 'issued': return 'Создано приглашение · мест ' + d.max_uses + ' · дней ' + d.ttl_days
    case 'revoked': return d.reason === 'restore' ? 'Приглашение отозвано после восстановления'
      : d.reason === 'grant_revoked' ? 'Приглашение отозвано вместе с правом' : 'Приглашение отозвано'
    case 'grant_changed': return !d.enabled ? 'Отозвано право приглашать · закрыто ссылок ' + d.revoked_count
      : d.previous_enabled ? 'Изменён лимит мест с ' + d.previous_quota + ' до ' + d.quota
        : 'Выдано право приглашать · мест ' + d.quota
    case 'policy_changed': return d.issuance_enabled ? 'Выпуск возобновлён' : 'Выпуск приостановлен'
    default: return s.audit
  }
}
