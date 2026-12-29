import { Phone } from 'lucide-react-native'
import { useCallback, useContext, useEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from 'react'
import { Platform, View } from 'react-native'
import type { Chat } from '../../api/chat'
import { hostedRoom, roomConfig, type Room, type RoomConfig } from '../../api/groupCalls'
import { credentials } from '../../platform/credentials'
import { roomLinks } from '../../platform/roomPath'
import { callActivities, readAdmission } from '../../platform/callActivities'
import { activityKind, type ActivityRoute } from '../../platform/callActivityPath'
import { Avatar } from '../../ui/Avatar'
import { Action, AppText, Loading, Notice } from '../../ui/controls'
import { layout, space } from '../../ui/metrics'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { GroupContext, type Entry } from './context'
import { Duration, Frame } from './Frame'
import { Meeting } from './Meeting'
import { ActivitySettings, retireAdmission, useActivitySettings } from './activities'

export function GroupProvider({ children, personal, minimizePersonal, protectedView }: {
  children: ReactNode; personal: boolean; minimizePersonal: (mini: boolean) => void; protectedView: boolean
}) {
  const { session, roomRevision, show, dialog, chat, leaveVoice } = useChats()
  const settings = useActivitySettings(session.session_id, session.profile.account_id)
  const [route, navigate] = useState<ActivityRoute>()
  const [config, configure] = useState<RoomConfig>()
  const [entry, select] = useState<Entry>()
  const [busy, setBusy] = useState(false)
  const [sharing, setSharing] = useState(false)
  const [refresh, update] = useState(0)
  const [problem, alert] = useState('')
  const [checking, setChecking] = useState(false)
  const [ready, setReady] = useState(false)
  const intent = useSyncExternalStore(roomLinks.subscribe, roomLinks.current)
  const enabled = !!roomRevision
  const needConfig = enabled || !!entry
  const visible = !!entry || dialog === 'write' || chat?.kind === 'group'
  const available = !!config?.enabled

  useEffect(() => {
    if (!needConfig) { configure(undefined); return }
    if (available) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    let retries = 0
    async function check() {
      try {
        const result = await roomConfig(controller.signal)
        if (controller.signal.aborted) return
        if (result.enabled) { configure(result); return }
      } catch { /* Calls and its media gateway can restart independently of chats. */ }
      finally { if (!controller.signal.aborted) setChecking(false) }
      // Only retry while a relevant screen is visible. Never poll all chats.
      if (!controller.signal.aborted && visible && retries < 3) {
        timer = setTimeout(check, 1500 * 2 ** retries++)
      }
    }
    setChecking(true)
    void check()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [needConfig, visible, available])

  const open = useCallback((next: Entry) => {
    if (entry || busy || personal) return
    const action = () => {
      show(null)
      select(next)
    }
    if (leaveVoice.current) leaveVoice.current(action)
    else action()
  }, [entry, busy, personal, show, leaveVoice])

  useEffect(() => {
    if (!intent) return
    if ('binding' in intent) {
      if (!callActivities || settings.error) { roomLinks.set(); return }
      if (!settings.values) return
      let cancelled = false
      const current = intent
      const { binding } = current
      async function follow() {
        const card = await callActivities?.current()
        if (cancelled || !card || card.binding !== binding || card.kind !== activityKind(current)) return
        if (card.kind === 'personal') {
          if (personal) { show(null); minimizePersonal(false) }
          return
        }
        if (personal) return
        if (card.kind === 'admission' && !entry) {
          const resume = await readAdmission(settings.owner, binding)
          if (cancelled) return
          if (!resume) { retireAdmission(binding, settings.owner.session); return }
          open({ id: resume.id, resume })
        } else if (!entry) return
        else show(null)
        navigate(current)
      }
      void follow().catch(() => {}).finally(() => {
        if (!cancelled && roomLinks.current() === intent) roomLinks.set()
      })
      return () => { cancelled = true }
    }
    roomLinks.set()
    if (entry || busy || personal) {
      alert('Сначала завершите текущий звонок.')
      return
    }
    if ('id' in intent) open({ id: intent.id })
    else if (intent.origin === credentials.origin()) open({ link: intent })
    else alert('Ссылка относится к другому серверу SimpleChat.')
  }, [intent, entry, busy, personal, open, settings.owner, settings.values, settings.error, minimizePersonal, show])
  useEffect(() => {
    if (!problem) return
    const timer = setTimeout(() => alert(''), 5000)
    return () => clearTimeout(timer)
  }, [problem])

  // Present after UIKit dismisses the "new chat" sheet. Once media has
  // connected, opening other sheets must keep the call component mounted.
  const scheduled = !!entry && !ready && !dialog
  useEffect(() => {
    if (!scheduled) return
    if (Platform.OS === 'web') { setReady(true); return }
    const t = setTimeout(() => setReady(true), 400)
    return () => clearTimeout(t)
  }, [scheduled])
  const close = useCallback(() => {
    navigate(undefined)
    select(undefined)
    setReady(false)
    setBusy(false)
    setSharing(false)
    update(value => value + 1)
  }, [])

  const value = useMemo(() => ({
    config: enabled && !personal ? config : undefined, busy, sharing, open, refresh,
  }), [enabled, personal, config, busy, sharing, open, refresh])
  return <ActivitySettings.Provider value={settings}><GroupContext.Provider value={value}>
    {!!problem && <Notice text={problem} />}
    {entry && ready && (config?.enabled && (!personal || busy)
      ? <Meeting entry={entry} config={config} actor={{ session: session.session_id }} revision={roomRevision} route={route}
        onActive={setBusy} onSharing={setSharing} onClose={close} protectedView={protectedView} />
      : <Frame title="Групповой звонок" close={close}>{checking ? <Loading text="Проверяем доступ…" />
        : <Notice text={personal ? 'Сначала завершите текущий звонок.' : 'Групповые звонки недоступны.'} />}</Frame>)}
    {children}
  </GroupContext.Provider></ActivitySettings.Provider>
}

export function RoomPanel({ chat }: { chat: Chat }) {
  const { colors } = useTheme()
  const { session, roomRevision, chat: active, reconnecting } = useChats()
  const context = useContext(GroupContext)
  const [snapshot, set] = useState<Room | null>(null)
  const current = useRef(chat)
  current.current = chat
  const canRead = context?.config?.enabled && chat.kind === 'group' && !reconnecting &&
    !context.busy && chat.membership_id === active?.membership_id
  useEffect(() => {
    if (!canRead) { set(null); return }
    const controller = new AbortController()
    // Coalesce bursts. Only the visible conversation asks for a fresh snapshot.
    const timer = setTimeout(() => {
      void hostedRoom(session.session_id, controller.signal, current.current).then(result => {
        if (!controller.signal.aborted) set(result.room)
      }).catch(() => { if (!controller.signal.aborted) set(null) })
    }, 120)
    return () => { clearTimeout(timer); controller.abort() }
  }, [canRead, session.session_id, chat.membership_id, roomRevision, context?.refresh])
  if (!canRead || !context || !snapshot || snapshot.chat_id !== chat.chat_id || snapshot.state !== 'active') return null
  return <View style={[layout.row, { backgroundColor: colors.surface, paddingVertical: space.xs, paddingHorizontal: space.md,
    borderBottomWidth: 1, borderColor: colors.divider, flexWrap: 'wrap' }]}>
    <View style={{ flex: 1, minWidth: 96, gap: 2 }}>
      <AppText variant="headline">Идёт звонок</AppText>
      <View style={{ flexDirection: 'row', gap: space.sm, alignItems: 'center' }}>
        {snapshot.started_at && <Duration start={snapshot.started_at} />}
        <AppText tone="secondary" variant="caption">{snapshot.count}/{snapshot.limit}</AppText>
        <View style={{ flexDirection: 'row' }}>
          {snapshot.participants.slice(0, 3).map(person =>
            <View key={person.id} style={{ marginLeft: -4 }}><Avatar name={person.name} size={20} /></View>)}
        </View>
      </View>
    </View>
    <Action label="Присоединиться" icon={Phone} onPress={() => context.open({ id: snapshot.id })} />
  </View>
}
