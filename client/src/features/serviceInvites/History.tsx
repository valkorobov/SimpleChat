import { Ban, UserRound, X } from 'lucide-react-native'
import { useState } from 'react'
import { View } from 'react-native'
import { serviceInvites, type InviteInfo, type InviteStatus } from '../../api/serviceInvites'
import { AppText, ListRow, Separator } from '../../ui/controls'
import { useDialogBack } from '../../ui/dialogStep'
import { space } from '../../ui/metrics'
import { useChats } from '../chatContext'
import { Label, Note, Option, Section } from '../groups/controls'
import { Feedback, Filter, Pages } from './controls'
import { useInviteCommand, useInvitePages } from './queries'
import { date, s } from './strings'

function RedemptionList({ id }: { id: string }) {
  const { session } = useChats()
  const query = useInvitePages(['activations', id], serviceInvites(session.session_id).redemptions(id))
  return <Pages query={query}>{row => <View key={row.account_id}>
    <AppText selectable>@{row.username}</AppText>
    <Note>{date(row.redeemed_at)}</Note>
  </View>}</Pages>
}

function Redemptions({ id }: { id: string }) {
  const [expanded, setExpanded] = useState(false)
  useDialogBack(expanded, () => setExpanded(false))
  return <>
    <ListRow label={s.activation} disclosure={!expanded} onPress={() => setExpanded(!expanded)} />
    {expanded && <RedemptionList id={id} />}
  </>
}

export function Revoke({ item }: { item: InviteInfo }) {
  const { session } = useChats()
  const task = useInviteCommand()
  return <>
    <Option key={item.uses} icon={Ban} symbol="nosign" label={s.revoke} disabled={task.busy} danger
      confirmation={s.revokeNote(item.max_uses - item.uses)} confirmLabel={s.confirm}
      onPress={() => void task.run(serviceInvites(session.session_id).revoke(item.invite_id))} />
    <Feedback task={task} />
  </>
}

type Issuer = Pick<InviteInfo, 'issuer_id' | 'issuer_username'>

export function History({ admin }: { admin: boolean }) {
  const { session } = useChats()
  const [status, setStatus] = useState<InviteStatus | 'all'>('all')
  const [issuer, setIssuer] = useState<Issuer>()
  const [selected, select] = useState<string>()
  const filter = { status: status === 'all' ? undefined : status, issuer_id: issuer?.issuer_id }
  const query = useInvitePages(['history', filter], serviceInvites(session.session_id).history(filter))
  useDialogBack(!!selected, () => select(undefined))
  return <View style={{ gap: space.sm }}>
    <Label>{s.history}</Label>
    <Filter labels={s.filters} selected={status} change={value => { setStatus(value); select(undefined) }} />
    {issuer && <Option label={s.clear + ' · @' + issuer.issuer_username} icon={X} symbol="xmark"
      onPress={() => { setIssuer(undefined); select(undefined) }} />}
    <Pages query={query}>{item => {
      const open = selected === item.invite_id
      const summary = s.redeemed(item.uses, item.max_uses)
      return <Section key={item.invite_id}>
        <ListRow label={s.historyLabel(item.invite_id)} value={s.status[item.status]} disclosure={!open}
          subtitle={(admin ? '@' + item.issuer_username + ' · ' : '') + summary + ' · ' + date(item.created_at)}
          onPress={() => select(open ? undefined : item.invite_id)} />
        {open && <View style={{ padding: space.md, gap: space.sm }}>
          <Separator />
          <AppText selectable variant="callout">{item.invite_id}</AppText>
          <Note>{item.revoked_at ? s.status.revoked + ' · ' + date(item.revoked_at) : s.until(item.expires_at)}</Note>
          {admin && !issuer && <Option label={s.invitationList(item.issuer_username)} icon={UserRound} symbol="person"
            onPress={() => setIssuer({ issuer_id: item.issuer_id, issuer_username: item.issuer_username })} />}
          {item.status === 'active' && <Revoke item={item} />}
          {admin && item.uses > 0 && <Redemptions id={item.invite_id} />}
        </View>}
      </Section>
    }}</Pages>
  </View>
}
