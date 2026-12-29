import { Ban, Check, Copy, Link2, MailPlus, MessageCircle, PhoneOff, RefreshCw, Share2, UserPlus } from 'lucide-react-native'
import { useContext, useEffect, useState } from 'react'
import { Platform, Share, View } from 'react-native'
import { chatCommands, type Member } from '../../api/groups'
import type { Room, RoomConfig } from '../../api/groupCalls'
import { credentials } from '../../platform/credentials'
import { linkAddress } from '../../platform/roomPath'
import { Action, AppText, Field, ListRow, StatusText } from '../../ui/controls'
import { getCopyText } from '../../ui/interactions'
import { space } from '../../ui/metrics'
import { ChatContext, useChats } from '../chatContext'
import { Label, Note, Option, Section } from '../groups/controls'
import { audience } from './Frame'
import type { MeetingState } from './useMeeting'

function Recipients({ meeting, room, link, close }: {
  meeting: MeetingState; room: Room; link?: string; close: () => void
}) {
  const { chats, sendRoomLink, session } = useChats()
  const chat = chats.find(item => item.chat_id === room.chat_id)
  const [roster, setRoster] = useState<Member[]>()
  const [failed, setFailed] = useState(false)
  const [query, search] = useState('')
  const [selected, select] = useState<string>()
  const [sent, setSent] = useState<string[]>([])
  const [feedback, setFeedback] = useState('')
  const [retry, refresh] = useState(0)
  useEffect(() => {
    if (link || chat?.kind !== 'group') return
    const controller = new AbortController()
    setFailed(false)
    void chatCommands(session.session_id, chat).members(controller.signal).then(result => {
      if (!controller.signal.aborted) setRoster(result.items)
    }).catch(() => { if (!controller.signal.aborted) setFailed(true) })
    return () => controller.abort()
  }, [session.session_id, chat?.membership_id, link, retry])

  const people = new Map<string, string>()
  if (room.access !== 'members') {
    for (const row of chats) {
      if (row.peer && !row.blocked && !row.hidden) people.set(row.peer.account_id, row.title)
    }
  }
  for (const user of roster ?? []) {
    if (user.account_id !== session.profile.account_id) people.set(user.account_id, user.display_name)
  }
  const options = (link ? chats.filter(row => !row.hidden && !row.blocked)
    .map(row => ({ id: row.membership_id, name: row.title, send: async () => sendRoomLink(row, link) }))
    : [...people].map(([id, name]) => ({ id, name, send: () => meeting.act('invite', { account_id: id }) })))
    .filter(option => option.name.toLowerCase().includes(query.trim().toLowerCase()))
  return <View style={{ gap: space.sm }}>
    <Label>{link ? 'Отправить в SimpleChat' : 'Пригласить лично'}</Label>
    {link && <Note>Ссылка останется в сообщении и его копиях. Её можно отозвать.</Note>}
    <Field placeholder="Поиск" accessibilityLabel="Поиск адресата" value={query} onChangeText={value => {
      search(value)
      select(undefined)
    }} />
    {failed && <Action label="Повторить загрузку участников" secondary onPress={() => refresh(value => value + 1)} />}
    {!options.length && <Note>{chat && !roster && !link && !failed ? 'Загружаем участников…' : 'Нет доступных адресатов'}</Note>}
    {!!feedback && <StatusText variant="callout">{feedback}</StatusText>}
    {options.map(({ id, name, send }) => sent.includes(id)
      ? <AppText key={id} tone="secondary">{name} · {link ? 'В очереди отправки' : 'Приглашение отправлено'}</AppText>
      : selected !== id
        ? <ListRow key={id} icon={link ? MessageCircle : UserPlus} label={name} onPress={() => select(id)} />
        : <Action key={id} icon={Check} label={(link ? 'Отправить в «' : 'Пригласить «') + name + '»'}
          busy={meeting.busy} onPress={async () => {
            if (await send()) {
              setSent(list => [...list, id])
              select(undefined)
              setFeedback(link ? 'Ссылка добавлена в очередь сообщений.' : 'Приглашение отправлено.')
            } else setFeedback('Отправить не удалось.')
          }} />)}
    <Action label="Готово" secondary onPress={close} />
  </View>
}

export function Sharing({ meeting, room, config }: { meeting: MeetingState; room: Room; config: RoomConfig }) {
  const chats = useContext(ChatContext)
  const [feedback, inform] = useState('')
  const [picker, pick] = useState<'chats' | 'people'>()
  const copy = getCopyText()
  const code = meeting.code
  const link = code && room.has_link ? linkAddress({ origin: credentials.origin(), code }) : undefined
  useEffect(() => { inform(''); pick(undefined) }, [link])
  if (!chats || !room.host) return null
  async function share() {
    if (!link) return
    try {
      if (Platform.OS === 'web') await navigator.share({ title: 'Звонок SimpleChat', url: link })
      else await Share.share({ message: link })
    } catch (reason) {
      if (!(reason instanceof Error && reason.name === 'AbortError')) inform('Не удалось поделиться ссылкой.')
    }
  }
  if (picker) return <Recipients room={room} meeting={meeting} link={picker === 'chats' ? link : undefined}
    close={() => pick(undefined)} />
  return <>
    <Section>
      <Label>Приглашения</Label>
      <Note>{audience[room.access]}{room.approval && room.access !== 'members' ? ' · с одобрением' : ''}</Note>
      {link && <>
        <AppText selectable variant="callout" style={{ paddingVertical: space.md }}>{link}</AppText>
        {copy && <ListRow label="Скопировать ссылку" icon={Copy} action onPress={() => {
          void copy(link).then(() => inform('Ссылка скопирована.'), () => inform('Не удалось скопировать ссылку.'))
        }} />}
        <ListRow label="Отправить в SimpleChat" icon={MessageCircle} action onPress={() => pick('chats')} />
        {(Platform.OS !== 'web' || typeof navigator.share === 'function') &&
          <ListRow label="Поделиться" icon={Share2} action onPress={share} />}
        {!!feedback && <StatusText variant="callout">{feedback}</StatusText>}
      </>}
      {room.has_link && !link && <Note>Старую ссылку можно заменить новой.</Note>}
      {config.invites && room.state === 'active' && <ListRow label="Пригласить лично" icon={MailPlus}
        action onPress={() => pick('people')} />}
      <Option icon={room.has_link ? RefreshCw : Link2} disabled={meeting.busy}
        label={room.has_link ? 'Заменить ссылку' : 'Создать ссылку'}
        confirmation={room.has_link ? 'Старая ссылка и заявки по ней перестанут действовать.' : undefined}
        onPress={() => void meeting.act('link')} />
      {room.has_link && <Option label="Отозвать ссылку" icon={Ban} disabled={meeting.busy}
        confirmation="Новые участники больше не смогут войти по этой ссылке. Текущий разговор продолжится."
        onPress={() => void meeting.act('revoke')} />}
    </Section>
  </>
}

export function EndRoom({ meeting }: { meeting: MeetingState }) {
  return <Option icon={PhoneOff} label="Завершить для всех" danger disabled={meeting.busy}
    confirmation="Все участники отключатся. Приглашения и ссылка перестанут действовать."
    onPress={() => void meeting.act('end')} />
}
