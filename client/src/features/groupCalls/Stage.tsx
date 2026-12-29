import { Check, ChevronLeft, ChevronRight, Crown, Lock, LockOpen, Maximize2, Mic, MicOff, MonitorOff, MoreHorizontal,
  PhoneOff, PictureInPicture2, Pin, SwitchCamera, UserMinus, UserRound, Users, Video, VideoOff, X } from 'lucide-react-native'
import { useEffect, useState } from 'react'
import { Pressable, StyleSheet, View, useWindowDimensions } from 'react-native'
import { useSafeAreaInsets } from 'react-native-safe-area-context'
import type { Grant, Person, Room, RoomConfig } from '../../api/groupCalls'
import { Avatar } from '../../ui/Avatar'
import { Action, AppText, IconButton, Notice, StatusText } from '../../ui/controls'
import { layout, radius, space } from '../../ui/metrics'
import { DarkSurface, useTheme } from '../../ui/theme'
import { Label, Note, Option, Section } from '../groups/controls'
import { audience, Duration, Frame } from './Frame'
import { MediaVideo, useRoomMedia, type RoomMedia } from './media'
import { ScreenActions, useScreen } from './Screen'
import { EndRoom, Sharing } from './Sharing'
import type { MeetingState } from './useMeeting'

function name(person: Person) {
  // Keep the guest label visible even when the name is truncated in a tile.
  return (person.guest ? 'Гость · ' : person.host ? 'Ведущий · ' : '') + person.name
}

function Gallery({ room, media, watching, fail }: {
  room: Room; media: RoomMedia; watching?: string; fail: (message: string) => void
}) {
  const { colors } = useTheme()
  const { width, height } = useWindowDimensions()
  const [pinned, pin] = useState<string>()
  const [page, go] = useState(0)
  const focus = room.participants.find(person => person.id === pinned)
  const grid = width < 680 ? 4 : 8
  const pages = Math.ceil(room.participants.length / grid)
  const index = Math.min(page, Math.max(pages - 1, 0))
  const visible = focus ? [focus] : room.participants.slice(index * grid, index * grid + grid)
  const columns = visible.length < 2 ? 1 : visible.length > 4 ? (visible.length > 6 ? 4 : 3) : 2
  const rows = Math.max(1, Math.ceil(visible.length / columns))
  const cellHeight = Math.max(108, Math.min(402, Math.floor((height - (watching ? 475 : 296)) / rows)))
  return <>
    {watching && <View style={{ overflow: 'hidden', borderRadius: radius.panel }}>
      <MediaVideo identity={watching} screen style={{ width: '100%', aspectRatio: 16 / 9 }} />
    </View>}
    <View testID="room-gallery" style={{ flexDirection: 'row', flexWrap: 'wrap' }}>
      {visible.map(person => {
        const participant = media.participants.find(item => item.identity === person.id)
        const isLocal = person.id === room.self_id
        const camera = participant?.camera && !participant.sharing
        const tileName = name(person)
        return <View key={person.id} style={{ width: columns === 1 ? '100%' : columns === 2 ? '50%' :
          columns === 3 ? '33.333%' : '25%', padding: space.xs }}>
          <Pressable accessibilityRole="button" onPress={() => pin(focus ? undefined : person.id)}
            accessibilityLabel={(focus ? 'Открепить ' : 'Закрепить ') + tileName}
            style={({ pressed }) => ({
              height: cellHeight, alignItems: 'center', justifyContent: 'center', overflow: 'hidden', opacity: pressed ? .85 : 1,
              borderWidth: 2, borderColor: participant?.speaking ? colors.accent : 'transparent',
              backgroundColor: colors.surface, borderRadius: radius.button,
            })}>
            {camera ? <MediaVideo identity={person.id} style={StyleSheet.absoluteFill} />
              : <Avatar name={person.name} size={Math.min(86, cellHeight / 2)} />}
            <View style={styles.caption}>
              {participant?.mic ? <Mic size={15} color="white" /> : <MicOff size={15} color="white" />}
              {focus && <Pin size={14} color="white" />}
              <AppText numberOfLines={1} variant="caption" style={{ flexShrink: 1, color: '#fff' }}>
                {isLocal ? 'Вы' : tileName}
              </AppText>
            </View>
            {(participant?.quality === 'lost' || participant?.quality === 'poor') && <View style={styles.weak}>
              <AppText variant="caption" style={{ color: '#fff' }}>Слабая связь</AppText>
            </View>}
          </Pressable>
          {camera && !isLocal && media.canPiP && <View style={{ position: 'absolute', right: 6, top: 6,
            backgroundColor: colors.backdrop, borderRadius: radius.round }}>
            <IconButton label={'Картинка в картинке · ' + tileName} icon={PictureInPicture2}
              onPress={() => { void media.enterPiP(person.id).catch(() => fail('Окно видео недоступно.')) }} />
          </View>}
        </View>
      })}
    </View>
    {pages > 1 && !focus && <View style={[layout.row, { justifyContent: 'center' }]}>
      <IconButton icon={ChevronLeft} label="Предыдущие участники" disabled={!index} onPress={() => go(index - 1)} />
      <AppText>{index + 1} из {pages}</AppText>
      <IconButton icon={ChevronRight} label="Следующие участники" disabled={index + 1 >= pages}
        onPress={() => go(index + 1)} />
    </View>}
    {!!focus && <Action label="Показать всех" secondary onPress={() => pin(undefined)} />}
  </>
}

function Participants({ room, meeting }: { room: Room; meeting: MeetingState }) {
  const [expanded, expand] = useState<string>()
  const { act, busy } = meeting
  return <>
    {!!room.waiting.length && <Section>
      <Label>Запросы на вход</Label>
      {room.waiting.map(person => <View key={person.id} style={layout.row}>
        <AppText style={{ flex: 1 }}>{name(person)}</AppText>
        <IconButton icon={Check} label={'Принять · ' + person.name} disabled={busy}
          onPress={() => void act('approve', { target: person.id })} />
        <IconButton icon={X} label={'Отклонить · ' + person.name} disabled={busy}
          onPress={() => void act('reject', { target: person.id })} />
      </View>)}
    </Section>}
    <Section>
      <Label>В звонке · {room.count} из {room.limit}</Label>
      {room.participants.map(person => <View key={person.id}>
        <View style={layout.row}>
          <Avatar name={person.name} size={36} />
          <AppText style={{ flex: 1 }}>{name(person)}{room.self_id === person.id ? ' · Вы' : ''}</AppText>
          {room.host && room.self_id !== person.id && <IconButton label={'Действия · ' + person.name}
            icon={MoreHorizontal} selected={expanded === person.id}
            onPress={() => expand(expanded === person.id ? undefined : person.id)} />}
        </View>
        {room.host && expanded === person.id && <>
          <Option icon={MicOff} label="Отключить микрофон" disabled={busy} onPress={() => void act('mute', { target: person.id })} />
          {!room.chat_id && !person.guest && <Option icon={Crown} label="Передать управление" disabled={busy}
            confirmation="Управлять звонком будет выбранный участник."
            onPress={() => void act('transfer', { target: person.id })} />}
          <Option icon={UserMinus} label="Исключить из звонка" disabled={busy} danger
            confirmation="Участник потеряет доступ к этому разговору."
            onPress={() => void act('kick', { target: person.id })} />
        </>}
      </View>)}
    </Section>
    {room.host && <Option icon={room.locked ? LockOpen : Lock} label={room.locked ? 'Открыть вход' : 'Закрыть вход'}
      disabled={busy} onPress={() => void act('lock', { enabled: !room.locked })} />}
  </>
}

export function Stage({ meeting, room, config, grant, mic, camera, protectedView, onSharing }: {
  meeting: MeetingState; room: Room; config: RoomConfig; grant: Grant; mic: boolean; camera: boolean
  protectedView?: boolean; onSharing?: (on: boolean) => void
}) {
  const { colors } = useTheme()
  const [tab, select] = useState<'call' | 'people' | 'leave'>('call')
  const { top } = useSafeAreaInsets()
  const { width } = useWindowDimensions()
  const { close, fail, setMini, binding, route, reconcile } = meeting
  const media = useRoomMedia({ ...grant, mic, camera, binding,
    startedAt: room.started_at ? Date.parse(room.started_at) / 1000 : Date.now() / 1000 }, room)
  useEffect(() => {
    if (!route || route.binding !== binding) return
    setMini(false)
    select(route.action === 'leave' ? 'leave' : 'call')
    if (route.action !== 'people') return
    let active = true
    void reconcile(room.id).then(value => {
      if (active && value?.host) select('people')
    }).catch(() => { if (active) fail('Не удалось проверить запросы на вход.') })
    return () => { active = false }
  }, [route, binding, room.id, reconcile, setMini, fail])
  const screen = useScreen({ room, meeting, media, protectedView, onSharing })
  const speaker = room.participants.find(person => media.participants.some(track =>
    !track.local && track.speaking && track.identity === person.id))
  const thumbnail = width >= 360 && !protectedView && media.participants.find(track =>
    !track.local && track.camera && (track.speaking || !speaker))
  const missingHost = room.locked && !room.participants.some(person => person.host)
  const connected = media.state === 'connected'
  const note = media.state === 'failed' ? 'Соединение прервано' :
    media.state === 'reconnecting' || meeting.offline ? 'Восстанавливаем соединение…' :
      !connected ? 'Подключаемся…' : missingHost ? 'Ведущий вышел' :
        room.waiting.length ? 'Запросы на вход · ' + room.waiting.length :
        speaker ? 'Говорит ' + name(speaker) : 'В звонке · ' + room.count
  function leave() {
    if (room.host) {
      select('leave')
      setMini(false)
    } else close()
  }
  function change(action: Promise<void>) {
    fail('')
    void action.catch(() => fail('Не удалось изменить настройку. Проверьте доступ к устройству.'))
  }
  const microphone = <IconButton label={media.mic ? 'Выключить микрофон' : 'Включить микрофон'}
    icon={media.mic ? Mic : MicOff} disabled={!connected} selected={media.mic}
    onPress={() => change(media.setMic(!media.mic))} />
  const video = config.video && <IconButton label={media.camera ? 'Выключить камеру' : 'Включить камеру'}
    icon={media.camera ? Video : VideoOff} disabled={!connected || media.sharing} selected={media.camera}
    onPress={() => change(media.setCamera(!media.camera))} />
  const hangup = <IconButton label="Выйти из звонка" icon={PhoneOff} danger onPress={leave} />
  if (meeting.mini) return <View style={[layout.row, { gap: space.xs, paddingHorizontal: space.sm, paddingTop: top,
    backgroundColor: colors.surface, borderBottomWidth: 1, borderColor: colors.divider }]}>
    {thumbnail && <View style={{ width: 52, height: 36, borderRadius: space.sm, overflow: 'hidden' }}>
      <MediaVideo identity={thumbnail.identity} style={StyleSheet.absoluteFill} />
    </View>}
    <Pressable accessibilityRole="button" accessibilityLabel="Развернуть групповой звонок"
      style={({ pressed }) => ({ flex: 1, minWidth: 0, opacity: pressed ? .7 : 1 })} onPress={() => setMini(false)}>
      <AppText variant="callout" numberOfLines={1}>{note}</AppText>
      {room.started_at && <Duration start={room.started_at} />}
    </Pressable>
    {microphone}
    {media.sharing ? <IconButton label="Остановить показ" icon={MonitorOff} onPress={screen.stop} /> : video}
    <IconButton label="Вернуться к участникам" icon={Maximize2} onPress={() => setMini(false)} />
    {hangup}
  </View>
  const controls = <View style={[layout.row, { justifyContent: 'center', gap: space.xs, flexWrap: 'wrap' }]}>
    {microphone}{video}
    {media.camera && <IconButton label="Сменить камеру" icon={SwitchCamera} onPress={() => change(media.switchCamera())} />}
    <IconButton label={tab === 'people' ? 'Вернуться к звонку' : 'Участники и приглашения'}
      icon={Users} selected={tab === 'people'} onPress={() => select(tab === 'people' ? 'call' : 'people')} />
    {hangup}
  </View>
  const closePanel = 'session' in meeting.actor ? () => setMini(true) : close
  return <Frame title={tab === 'leave' ? 'Выйти из звонка?' : tab === 'people' ? 'Участники' : 'Групповой звонок'}
    subtitle={<View style={{ flexDirection: 'row', alignItems: 'center', gap: space.sm }}>
      {room.started_at && <Duration start={room.started_at} />}
      <AppText variant="caption" tone="secondary" style={{ flexShrink: 1 }} numberOfLines={1}>{note}</AppText>
    </View>}
    back={tab !== 'call' ? () => select('call') : undefined}
    stage={tab === 'call'} compact={'session' in meeting.actor} close={closePanel} footer={tab !== 'leave' && controls}>
    {!!meeting.error && <Notice text={meeting.error} />}
    {missingHost && <StatusText>Ведущий вышел. Если он не вернётся в течение двух минут, звонок завершится.</StatusText>}
    {!!media.error && <Notice text={media.error} />}
    {media.audioBlocked && <Action icon={Mic} label="Включить звук" onPress={() => change(media.playAudio())} />}
    {tab === 'call' && <>
      <View style={styles.line}>
        <AppText variant="caption" tone="secondary">{audience[room.access]}{room.locked ? ' · Вход закрыт' : ''}</AppText>
        {room.waiting.length > 0 && <Action label={'Рассмотреть заявки · ' + room.waiting.length}
          onPress={() => select('people')} icon={UserRound} />}
      </View>
      <DarkSurface><Gallery room={room} media={media} watching={screen.watching} fail={fail} /></DarkSurface>
      {media.state === 'failed' && <StatusText>Выйдите из звонка и присоединитесь снова.</StatusText>}
      {config.screen && connected && <ScreenActions meeting={meeting} room={room} media={media} screen={screen}
        protectedView={protectedView} />}
    </>}
    {tab === 'people' && <>
      <Participants room={room} meeting={meeting} />
      <Sharing room={room} config={config} meeting={meeting} />
      {room.host && <EndRoom meeting={meeting} />}
    </>}
    {tab === 'leave' && <>
      {room.host && <Note>Если в звонке не останется ведущего, он завершится через две минуты.
        {room.chat_id ? ' Управление может взять администратор группы.' : ' Можно заранее передать управление.'}</Note>}
      <Action label="Выйти" onPress={close} />
      {room.host && <>
        <Action label="Открыть участников" secondary onPress={() => select('people')} />
        <EndRoom meeting={meeting} />
      </>}
    </>}
  </Frame>
}

const styles = StyleSheet.create({
  caption: { position: 'absolute', left: 5, right: 5, bottom: 5, borderRadius: 10, paddingHorizontal: space.sm,
    backgroundColor: 'rgba(0,0,0,.68)', flexDirection: 'row', alignItems: 'center', paddingVertical: 5, gap: space.xs },
  weak: { position: 'absolute', left: 5, top: 5, borderRadius: 8, padding: 5, backgroundColor: 'rgba(0,0,0,.68)' },
  line: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: space.sm,
    paddingHorizontal: space.sm },
})
