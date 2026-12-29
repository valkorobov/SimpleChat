import { randomUUID } from 'expo-crypto'
import { Monitor, MonitorOff } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { View } from 'react-native'
import type { Room } from '../../api/groupCalls'
import { Action, AppText } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { Note } from '../groups/controls'
import type { RoomMedia } from './media'
import type { MeetingState } from './useMeeting'

type Props = {
  meeting: MeetingState; room: Room; media: RoomMedia
  protectedView?: boolean; onSharing?: (on: boolean) => void
}

export function useScreen({ meeting, room, media, protectedView, onSharing }: Props) {
  const { screen_id: source, self_id: self, viewers } = room
  const { setSharing, sharing, acceptScreen, state, updateViewers, screenStop = 0 } = media
  const { act, fail } = meeting
  const presenting = !!source && source === self
  const [approved, setApproved] = useState<string>()
  const watching = source && source === approved && self && viewers.includes(self) && state === 'connected'
    ? source : undefined
  const roster = viewers.slice().sort().join(',')
  const hadScreen = useRef(false)
  const lastStop = useRef(0)
  const [stopping, setStopping] = useState<string>()
  const attempted = useRef<Room | null>(null)
  const [choosing, choose] = useState(false)
  const requested = useRef(false)

  useEffect(() => {
    onSharing?.(sharing)
    return () => onSharing?.(false)
  }, [sharing, onSharing])

  useEffect(() => {
    if (source !== approved || state !== 'connected') setApproved(undefined)
    if (!watching) return
    void acceptScreen(watching, true).catch(() => fail('Не удалось начать просмотр экрана.'))
    return () => { void acceptScreen(watching, false).catch(() => {}) }
  }, [source, watching, approved, state, acceptScreen, fail])

  useEffect(() => {
    if (state !== 'reconnecting' || !source) return
    if (!presenting && requested.current) void act('watch', { enabled: false })
  }, [state, source, presenting, act])

  useEffect(() => {
    const stopped = screenStop > lastStop.current
    lastStop.current = screenStop
    if (!presenting) {
      attempted.current = null
      setStopping(undefined)
    }
    if (!sharing) {
      if (presenting && (hadScreen.current || stopped || state === 'reconnecting')) {
        setStopping(id => id ?? randomUUID())
      }
      hadScreen.current = false
      return
    }
    hadScreen.current = true
    if (!presenting || !roster || protectedView || state !== 'connected') {
      void setSharing(false).catch(() => fail('Остановите трансляцию в системном меню.'))
      return
    }
    // Changing the allow-list should never require a second capture prompt.
    void updateViewers(roster.split(',')).catch(() => {
      void setSharing(false).catch(() => {})
      fail('Не удалось обновить список зрителей. Показ остановлен.')
    })
  }, [presenting, roster, sharing, protectedView, state, setSharing, updateViewers, screenStop, fail])

  // Native capture can stop while JS is suspended or another room command
  // is in flight. Retry with the same id only after a fresh server snapshot.
  useEffect(() => {
    if (!stopping || !presenting || meeting.busy || attempted.current === room) return
    attempted.current = room
    void act('screen', { enabled: false }, stopping)
  }, [stopping, presenting, meeting.busy, room, act])

  async function begin() {
    if (!presenting || !viewers.length || protectedView || choosing || stopping) return
    choose(true)
    try { await setSharing(true, viewers) }
    catch { fail('Не удалось начать показ. Проверьте разрешение на захват экрана.') }
    finally { choose(false) }
  }
  async function watch(enabled: boolean) {
    requested.current = enabled
    setApproved(undefined)
    if (await act('watch', { enabled }) && enabled && source) setApproved(source)
  }
  async function stop() {
    if (sharing) await setSharing(false).catch(() => fail('Остановите показ в системном меню.'))
    else await act('screen', { enabled: false })
  }
  return { presenting, watching, begin, choosing, stopping, watch, stop }
}

export function ScreenActions({ meeting, room, media, screen, protectedView }: Props & { screen: ReturnType<typeof useScreen> }) {
  const { screen_id: source, self_id: self } = room
  const { act, busy } = meeting
  if (!source) return media.canShare && !protectedView
    ? <Action label="Предложить показ экрана" icon={Monitor} secondary disabled={busy}
      onPress={() => void act('screen', { enabled: true })} /> : null
  const author = room.participants.find(person => person.id === source)
  if (screen.stopping) return <Note>Завершаем показ экрана…</Note>
  if (!screen.presenting) {
    const requested = !!screen.watching || (!!self && room.requests.includes(self))
    return <View style={{ gap: space.sm }}>
      <Note>{author?.name || 'Участник'} предлагает показать экран.</Note>
      <Action icon={requested ? MonitorOff : Monitor} secondary disabled={busy}
        label={screen.watching ? 'Прекратить просмотр' : requested ? 'Отменить запрос на просмотр' : 'Смотреть экран'}
        onPress={() => void screen.watch(!requested)} />
    </View>
  }
  const names = room.participants.filter(person => room.viewers.includes(person.id))
    .map(person => person.name + (person.guest ? ' (гость)' : ''))
  return <View style={{ gap: space.sm }}>
    <Note>{names.length ? 'Зрители — ' + names.join(', ') : 'Ждём согласия зрителей.'}</Note>
    {room.participants.filter(person => room.requests.includes(person.id)).map(person => <View key={person.id}
      style={{ gap: space.sm }}>
      <AppText>{person.name}{person.guest ? ' (гость)' : ''} хочет посмотреть экран</AppText>
      <Action label="Разрешить просмотр" disabled={busy}
        onPress={() => void act('allow', { enabled: true, target: person.id })} />
      <Action label="Отклонить просмотр" secondary disabled={busy}
        onPress={() => void act('allow', { enabled: false, target: person.id })} />
    </View>)}
    {!media.sharing && !!names.length && <>
      <Note>Скройте личные уведомления. Камера выключится. Звук устройств останется у вас.</Note>
      <Action label="Выбрать экран" disabled={!!protectedView || busy} busy={screen.choosing} icon={Monitor}
        onPress={screen.begin} />
    </>}
    <Action label={media.sharing ? 'Остановить показ' : 'Отменить предложение'} icon={MonitorOff} secondary
      disabled={busy} onPress={screen.stop} />
  </View>
}
