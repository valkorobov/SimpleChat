import { History as HistoryIcon, Pause, Play, Plus, Users } from 'lucide-react-native'
import { useEffect, useState } from 'react'
import { View } from 'react-native'
import { serviceInvites, type InviteAccess } from '../../api/serviceInvites'
import { isIOS } from '../../platform/apple'
import { Action, ListRow, Loading, Notice, Separator } from '../../ui/controls'
import { useDialogBack, useStepFocus, useStepTrigger } from '../../ui/dialogStep'
import { space } from '../../ui/metrics'
import { SheetDetail } from '../../ui/Sheet'
import { ru } from '../../ui/strings'
import { useChats } from '../chatContext'
import { Note, Option } from '../groups/controls'
import { SettingsGroup } from '../settings/Group'
import { Audit } from './Audit'
import { Feedback, Quota } from './controls'
import { Grants } from './Grants'
import { History } from './History'
import { Issue } from './Issue'
import { useInviteAccess, useInviteCommand } from './queries'
import { inviteError, s } from './strings'

type Page = 'issue' | 'grants' | 'audit'

function Policy({ access }: { access: InviteAccess }) {
  const { session } = useChats()
  const task = useInviteCommand()
  const pause = access.issuance_enabled
  return <>
    <Option key={access.policy_version} label={pause ? s.pause : s.resume} icon={pause ? Pause : Play}
      symbol={pause ? 'pause.circle' : 'play.circle'} disabled={task.busy} danger={pause}
      confirmation={pause ? s.confirmPause : s.confirmResume} confirmLabel={pause ? s.pauseAction : s.resumeAction}
      onPress={() => void task.run(serviceInvites(session.session_id).policy({
        expected_version: access.policy_version, issuance_enabled: !pause,
      }))} />
    <Feedback task={task} />
  </>
}

export function ServiceInvites() {
  const { show, dialog, inviteAttempt: [pending] } = useChats()
  const access = useInviteAccess()
  const [page, setPage] = useState<Page | undefined>(() => pending ? 'issue' : undefined)
  const close = () => setPage(undefined)
  const menu = useStepFocus(!page && !!access.data)
  const trigger = useStepTrigger(!!page)
  useDialogBack(!!page, close)
  const focus = useStepFocus(page === 'audit')
  const data = access.allowed ? access.data : undefined
  const denied = access.data === null || access.data?.role === 'none'
  useEffect(() => {
    if (denied) show(isIOS && dialog === 'serviceInvites' ? null : 'settings')
  }, [denied, dialog, show])

  if (denied) return null
  const unavailable = !access.online ? <Note>{s.offline}</Note>
    : access.error ? <>
      <Notice text={inviteError(access.error)} />
      <Action label={ru.tryAgain} busy={access.isFetching} onPress={() => void access.refetch()} />
    </> : <Loading text={ru.loading} />

  const admin = data?.role === 'admin'
  const detail = page === 'issue' ? <Issue access={data} close={close} unavailable={unavailable} />
    : admin && page === 'grants' ? <Grants />
    : admin && page === 'audit' ? <View ref={focus}><Audit /></View> : null
  if (detail && !isIOS) return detail

  return <View ref={menu} style={{ gap: space.lg }}>
    {page && detail && <SheetDetail title={s[page]} back={close}>{detail}</SheetDetail>}
    {!data ? unavailable : <>
      <Quota data={data} />
      {!data.issuance_enabled ? <Note>{s.paused}</Note> : data.available === 0 && <Note>{s.exhausted}</Note>}
      {pending ? <Action label={s.reconcile} onPress={() => setPage('issue')} />
        : <Action label={s.issue} icon={Plus} symbol="plus" onPress={() => setPage('issue')}
          disabled={!data.issuance_enabled || data.available === 0} />}
      {admin && <SettingsGroup title={s.admin}>
        <ListRow label={s.grants} icon={Users} symbol="person.2" disclosure {...trigger('grants', () => setPage('grants'))} />
        <ListRow label={s.audit} icon={HistoryIcon} symbol="clock.arrow.circlepath" disclosure {...trigger('audit', () => setPage('audit'))} />
        <Policy access={data} />
      </SettingsGroup>}
      <Separator />
      <History admin={admin} />
    </>}
  </View>
}
