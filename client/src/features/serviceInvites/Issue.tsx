import { randomUUID } from 'expo-crypto'
import { Copy, Link } from 'lucide-react-native'
import { useEffect, useState, type ReactNode } from 'react'
import { View } from 'react-native'
import { serviceInvites, type InviteAccess, type IssuedInvite } from '../../api/serviceInvites'
import { ApiError } from '../../api/transport'
import { credentials } from '../../platform/credentials'
import { previewInvite, uncertainIssue } from '../../sync/serviceInvites'
import { Action, AppText, Loading, Notice, Separator, StatusText } from '../../ui/controls'
import { useStepFocus } from '../../ui/dialogStep'
import { getCopyText } from '../../ui/interactions'
import { space } from '../../ui/metrics'
import { ru } from '../../ui/strings'
import { useChats } from '../chatContext'
import { Label, Note, Option } from '../groups/controls'
import { Feedback, NumberField } from './controls'
import { Revoke } from './History'
import { useInviteCommand, useInvitePages } from './queries'
import { inviteError, s } from './strings'

function Secret({ value, close }: { value: IssuedInvite; close: () => void }) {
  const [message, notify] = useState('')
  const focus = useStepFocus(true)
  const copy = getCopyText()
  const link = credentials.origin() + '/invite/' + value.invite_id
  function save(text: string, success: string) {
    if (copy) void copy(text).then(() => notify(success), () => notify(s.copyFailed))
  }
  return <View style={{ gap: space.md }} ref={focus}>
    <StatusText variant="headline">{s.issued}</StatusText>
    <Note>{s.until(value.expires_at)}</Note>
    <AppText>{s.codeNote}</AppText>
    <AppText selectable testID="service-invite-link">{link}</AppText>
    {copy && <Option label={s.link} icon={Link} symbol="link" onPress={() => save(link, s.copiedLink)} />}
    <Separator />
    <AppText selectable testID="service-invite-code">{value.code}</AppText>
    {copy && <Option label={s.code} icon={Copy} symbol="doc.on.doc" onPress={() => save(value.code, s.copiedCode)} />}
    {(!copy || message) && <StatusText>{message || s.copyFailed}</StatusText>}
    <Action label={s.done} onPress={close} />
  </View>
}

type Result = { request: string; value?: IssuedInvite }

function Receipt({ request, value, close, forget }: Result & { close: () => void; forget: () => void }) {
  const { session, inviteAttempt: [pending, remember] } = useChats()
  const read = serviceInvites(session.session_id).history({ request_id: request })
  const query = useInvitePages(['attempt', request], read)
  const item = query.items[0]
  // The same lookup handles lost responses and refreshes the visible code on
  // user.changed or expiry. Keep the one-time response through a failed read.
  const verified = !!value && item?.invite_id === value.invite_id && !query.error
  useEffect(() => {
    if (!verified) return
    if (pending === request) remember(undefined)
    if (item.status !== 'active') forget()
  }, [verified, item?.status, forget, pending, remember, request])
  if (verified && item.status === 'active') return <Secret value={value} close={close} />

  return <View style={{ gap: space.md }}>
    {!value && pending && <Label>{s.lost}</Label>}
    {query.isPending ? <Loading text={ru.loading} /> : query.error ? <Notice text={inviteError(query.error)} />
      : item ? <>
        <AppText>{s.historyLabel(item.invite_id)} · {s.status[item.status]}</AppText>
        {item.status === 'active' && <><Note>{s.found}</Note><Revoke item={item} /></>}
      </> : <Note>{s.missing}</Note>}
    {(!item || query.error) && <Action label={s.check} busy={query.isFetching} onPress={() => void query.refetch()} />}
    {query.isSuccess && <Action secondary label={s.done} onPress={() => { remember(undefined); close() }} />}
  </View>
}

export function Issue({ access, close, unavailable }: {
  access: InviteAccess | null | undefined; close: () => void; unavailable: ReactNode
}) {
  const { session, inviteAttempt: [pending, remember] } = useChats()
  const [places, setPlaces] = useState('1')
  const [days, setDays] = useState('7')
  const [issued, setIssued] = useState<Result>()
  const task = useInviteCommand()
  const focus = useStepFocus(!!access)
  if (!access) return unavailable
  const preview = previewInvite(access, places, days)
  function issue() {
    if (!preview.body || task.busy || pending) return
    const request_id = randomUUID()
    remember(request_id)
    void task.run(serviceInvites(session.session_id).issue({ ...preview.body, request_id }), result => {
      if (result?.code && result.invite_id) setIssued({ request: request_id, value: result })
    }, reason => {
      if (reason instanceof ApiError && !uncertainIssue(reason.status, reason.code)) remember(undefined)
    })
  }
  const request = issued?.request ?? pending
  if (request && !task.busy) return <Receipt request={request} value={issued?.value} close={close}
    forget={() => setIssued({ request })} />
  return <View ref={focus} style={{ gap: space.lg }}>
    <Label>{s.issue}</Label>
    <Note>{s.inviteNote}</Note>
    <NumberField label={s.count} value={places} change={value => { task.clear(); setPlaces(value) }}
      disabled={task.busy} error={!preview.max_uses ? s.badNumber : undefined} />
    <NumberField label={s.days} value={days} change={value => { task.clear(); setDays(value) }}
      disabled={task.busy} error={!preview.ttl_days ? s.badDays : undefined} />
    {!access.issuance_enabled ? <Note>{s.paused}</Note> : preview.remaining !== null &&
      (preview.remaining < 0 ? <Notice text={s.noSpace} /> : <Note>{s.after(preview.remaining)}</Note>)}
    <Feedback task={task} />
    <Action label={s.submit} busy={task.busy} confirmation disabled={!preview.body} onPress={issue} />
  </View>
}
