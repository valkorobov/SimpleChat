import { Check, Link2, Mic, MicOff, Phone, Video, VideoOff } from 'lucide-react-native'
import { useEffect, useState } from 'react'
import { Alert, AppState, Platform, View } from 'react-native'
import type { ActivityRoute } from '../../platform/callActivityPath'
import type { Chat } from '../../api/chat'
import type { Actor, Audience, RoomConfig, Room } from '../../api/groupCalls'
import { CheckRow } from '../../ui/CheckRow'
import { Action, AppText, IconButton, ListRow, Loading, Notice, StatusText } from '../../ui/controls'
import { radius, space } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import { Label, Note, Section } from '../groups/controls'
import type { Entry } from './context'
import { audience, Frame } from './Frame'
import { CameraPreview } from './media'
import { EndRoom, Sharing } from './Sharing'
import { Stage } from './Stage'
import { useMeeting, type MeetingState } from './useMeeting'

function Setup({ meeting, chat, config }: { meeting: MeetingState; chat?: Chat; config: RoomConfig }) {
  const [access, choose] = useState<Audience>(chat ? 'members' : 'accounts')
  const [approval, setApproval] = useState(true)
  const [mode, setMode] = useState<'audio' | 'video' | 'link'>()
  const external = !!chat && access !== 'members'
  const [confirm, setConfirm] = useState(false)
  const modes: Audience[] = chat ? ['members'] : ['accounts']
  if (chat && config.external) modes.push('accounts')
  if (config.guests && (!chat || config.external)) modes.push('guests')
  return <>
    {chat && <Label>{chat.title}</Label>}
    <Section>
      <Label>Кто может войти</Label>
      {modes.map(option => <ListRow key={option} label={audience[option]} value={option === access ? 'Выбрано' : undefined}
        icon={option === access ? Check : undefined} disabled={meeting.busy} onPress={() => {
          choose(option)
          setConfirm(false)
          setMode(undefined)
        }} />)}
    </Section>
    {access !== 'members' && <CheckRow label="Одобрять запросы на вход" checked={access === 'guests' || approval}
      onChange={setApproval} busy={meeting.busy || access === 'guests'} />}
    {external && <CheckRow label="Разрешить вход людям вне группы"
      detail="Им будет доступен только звонок." checked={confirm} onChange={setConfirm} busy={meeting.busy} />}
    <Note>До {config.limit} участников вместе с вами. Перед входом можно проверить камеру и микрофон.</Note>
    {(['audio', 'video', 'link'] as const).map(type => type === 'video' && !config.video ? null :
      <Action key={type} secondary={type !== 'audio'} disabled={meeting.busy || (external && !confirm)}
        busy={meeting.busy && type === mode}
        icon={type === 'audio' ? Phone : type === 'video' ? Video : Link2}
        label={type === 'audio' ? 'Начать голосовой звонок' : type === 'video' ? 'Начать видеозвонок' : 'Создать ссылку на звонок'}
        onPress={() => {
          setMode(type)
          void meeting.create({ access, approval: access === 'guests' || (access === 'accounts' && approval),
            media: type === 'video' ? 'video' : 'audio' })
        }} />)}
  </>
}

function Lobby({ room, meeting, config, mic, camera, setMic, setCamera }: {
  room: Room; meeting: MeetingState; config: RoomConfig; mic: boolean; camera: boolean
  setMic: (on: boolean) => void; setCamera: (on: boolean) => void
}) {
  const { colors } = useTheme()
  const [previewError, setPreviewError] = useState('')
  const canStart = room.state === 'pending' && room.host
  const full = room.count >= room.limit
  const wait = room.status === 'waiting'
  const approval = !room.host && !room.chat_id && room.status === 'outside' &&
    (room.approval || 'guest' in meeting.actor)
  const label = canStart ? 'Начать звонок' : approval ? 'Запросить вход' : 'Присоединиться'
  return <>
    <View style={{ backgroundColor: colors.surface, borderRadius: radius.panel, padding: space.md, gap: space.sm }}>
      <Label>{room.state === 'pending' ? 'Звонок ещё не начался' :
        (room.media === 'video' ? 'Видеозвонок' : 'Голосовой звонок') + ' · ' + room.count + ' из ' + room.limit}</Label>
      <Note>{audience[room.access]}</Note>
      {room.locked && <Note>Ведущий закрыл вход.</Note>}
      {full && <Note>Свободных мест пока нет.</Note>}
    </View>
    {wait ? <>
      <Loading text="Ждём одобрения ведущего…" />
      <Action label="Отозвать запрос" secondary onPress={meeting.close} />
    </> : (room.state === 'active' || canStart) && <>
      {camera && <CameraPreview style={{ width: '100%', aspectRatio: 16 / 9, borderRadius: radius.panel, overflow: 'hidden' }}
        onError={reason => { setCamera(false); setPreviewError(reason) }} />}
      {!!previewError && <Notice text={previewError} />}
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: space.sm }}>
        <IconButton label={mic ? 'Выключить микрофон' : 'Включить микрофон'} selected={mic}
          icon={mic ? Mic : MicOff} onPress={() => setMic(!mic)} />
        {config.video && <IconButton label={camera ? 'Выключить камеру' : 'Проверить камеру'}
          icon={camera ? Video : VideoOff} selected={camera} onPress={() => { setPreviewError(''); setCamera(!camera) }} />}
        <AppText variant="callout" tone="secondary" style={{ flex: 1 }}>
          {mic ? 'При входе микрофон включится' : 'Микрофон выключен'}
          {camera ? '. Видео видно только вам до входа.' : ''}
        </AppText>
      </View>
      {meeting.confirmAdmission && <Note>{meeting.fresh ? 'Вход разрешён. Подтвердите подключение.'
        : 'Проверяем разрешение на вход…'}</Note>}
      <Action label={label} disabled={full || (room.locked && !room.host) || (meeting.confirmAdmission && !meeting.fresh)} busy={meeting.busy}
        onPress={() => void meeting.act(canStart ? 'start' : 'join')} />
    </>}
    {room.host && <>
      <Sharing meeting={meeting} room={room} config={config} />
      <EndRoom meeting={meeting} />
    </>}
  </>
}

type Props = {
  actor: Actor; entry: Entry; config: RoomConfig; revision: number; onClose: () => void
  route?: ActivityRoute
  onActive?: (active: boolean) => void; onSharing?: (sharing: boolean) => void; protectedView?: boolean
}

export function Meeting({ config, onActive, onSharing, protectedView, ...props }: Props) {
  const state = useMeeting({ ...props, activities: config.call_activities })
  const { checking, room, ended, error, close, grant } = state
  const [mic, setMic] = useState(false)
  const [camera, setCamera] = useState(false)
  const { route, admission, fresh } = state
  const [handled, mark] = useState<ActivityRoute>()
  useEffect(() => {
    if (!route || route.binding !== admission || handled === route || grant || !room || !fresh) return
    mark(route)
    if (route.action === 'withdraw' && room.status === 'waiting') {
      Alert.alert('Отозвать запрос на вход?', undefined, [
        { text: 'Продолжить ожидание', style: 'cancel' },
        { text: 'Отозвать', style: 'destructive', onPress: close },
      ])
    }
  }, [route, admission, handled, room, fresh, grant, close])
  useEffect(() => {
    const listener = AppState.addEventListener('change', status => {
      if (status !== 'active') {
        setCamera(false)
        if (Platform.OS === 'ios') setMic(false)
      }
    })
    return () => listener.remove()
  }, [])
  useEffect(() => {
    onActive?.(!!grant)
    return () => onActive?.(false)
  }, [grant, onActive])
  if (room && grant && !ended) return <Stage meeting={state} config={config} room={room}
    mic={mic} camera={camera} grant={grant} protectedView={protectedView} onSharing={onSharing} />
  const create = 'create' in props.entry && props.entry
  return <Frame title={!room && create ? 'Создать звонок' : 'Групповой звонок'} close={close}>
    {ended ? <>
      <StatusText>{ended}</StatusText>
      <Action label="Закрыть окно" onPress={close} />
    </> : <>
      {checking ? <Loading text="Проверяем доступ…" />
        : room ? <Lobby room={room} meeting={state} config={config} camera={camera} mic={mic}
          setCamera={setCamera} setMic={setMic} />
        : create && !error ? <Setup meeting={state} config={config} chat={create.chat} /> : null}
      {state.offline && <Notice text="Проверяем соединение со звонком…" />}
      {!!error && <Notice text={error} />}
      {!checking && !room && !!error && <Action label="Повторить" onPress={state.retry} />}
    </>}
  </Frame>
}
