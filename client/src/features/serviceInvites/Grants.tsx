import { AtSign, UserMinus } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { View } from 'react-native'
import { findProfile, type Profile } from '../../api/chat'
import { serviceInvites, type InviteGrant } from '../../api/serviceInvites'
import { ApiError } from '../../api/transport'
import { username } from '../../sync/profile'
import { inviteNumber, quotaFloor } from '../../sync/serviceInvites'
import { Action, Field, ListRow, Loading, Notice, Separator } from '../../ui/controls'
import { useStepFocus } from '../../ui/dialogStep'
import { space } from '../../ui/metrics'
import { ru } from '../../ui/strings'
import { useChats } from '../chatContext'
import { Label, Note, Option, Person } from '../groups/controls'
import { Feedback, NumberField, Pages, Quota } from './controls'
import { useInviteCommand, useInvitePages } from './queries'
import { inviteError, s } from './strings'

function GrantEditor({ profile }: { profile: Profile }) {
  const { session } = useChats()
  const invites = serviceInvites(session.session_id)
  const query = useInvitePages(['grant', profile.account_id], invites.grants(profile.account_id))
  const task = useInviteCommand()
  const focus = useStepFocus(query.isSuccess)
  const [draft, setDraft] = useState<{ value: string; version: number }>()
  const [moved, setMoved] = useState(false)
  const grant = query.items[0]
  const version = grant?.version ?? 0
  const editing = draft?.version === version
  const text = editing ? draft.value : grant ? String(grant.quota) : ''
  const min = quotaFloor(grant)
  const quota = inviteNumber(text, min)
  const changed = draft && !editing
  const stale = moved || (grant && grant.username !== profile.username)

  function update(enabled: boolean) {
    if (stale || task.busy) return
    const limit = enabled ? quota : grant?.quota
    if (limit == null) return
    void task.run(async signal => {
      if (enabled) {
        const owner = await findProfile(session.session_id, profile.username, signal)
        if (owner.account_id !== profile.account_id) throw new ApiError(409, 'invite_target_changed')
      }
      return invites.grant(profile.account_id, {
        expected_version: version, quota: limit, enabled, username: enabled ? profile.username : undefined,
      })(signal)
    }, () => {
      task.notify(enabled ? grant?.enabled ? s.updated : s.granted : s.removed)
      setDraft(undefined)
    }, reason => {
      if (reason instanceof ApiError && (reason.status === 404 || reason.code === 'invite_target_changed')) setMoved(true)
    })
  }
  if (query.isPending) return <Loading text={ru.loading} />
  if (query.error) return <>
    <Notice text={inviteError(query.error)} />
    <Action label={ru.tryAgain} onPress={() => void query.refetch()} />
  </>
  if (stale) return <Notice text={s.changedName} />
  return <View ref={focus} style={{ gap: space.md }}>
    <Person person={profile} />
    {grant && <Quota data={grant} />}
    <NumberField label={s.limit} value={text} disabled={task.busy} change={value => {
      task.clear()
      setDraft({ value, version })
    }} error={text && quota === null ? s.minLimit(min) : undefined} />
    {!!changed && <Notice text={s.changed} />}
    <Feedback task={task} />
    <Action label={grant?.enabled ? s.change : s.give} busy={task.busy} confirmation
      disabled={quota === null || (grant?.enabled && quota === grant.quota)}
      onPress={() => update(true)} />
    {!!grant?.enabled && <Option label={s.remove} icon={UserMinus} symbol="person.badge.minus"
      key={version + '/' + grant.active_count} disabled={task.busy} danger confirmation={s.revokeGrant(grant.active_count)}
      confirmLabel={s.confirm} onPress={() => update(false)} />}
  </View>
}

export function Grants() {
  const { session } = useChats()
  const [name, setName] = useState('')
  const [found, setFound] = useState<Profile>()
  const [busy, setBusy] = useState(false)
  const [error, fail] = useState('')
  const search = useRef<AbortController | null>(null)
  useEffect(() => () => search.current?.abort(), [])
  const query = useInvitePages(['grants'], serviceInvites(session.session_id).grants())
  const focus = useStepFocus(true)

  async function lookup(row?: InviteGrant) {
    const handle = row?.username ?? username(name)
    if (!handle) return fail(ru.invalidName)
    search.current?.abort()
    const controller = new AbortController()
    search.current = controller
    setBusy(true)
    fail('')
    setFound(undefined)
    if (row) setName('@' + row.username)
    try {
      const current = await findProfile(session.session_id, handle, controller.signal)
      if (row && row.account_id !== current.account_id) fail(ru.ownerChanged)
      else if (session.profile.account_id === current.account_id) fail(ru.self)
      else setFound(current)
    } catch (reason) {
      if (!controller.signal.aborted) fail(inviteError(reason))
    } finally {
      if (!controller.signal.aborted) setBusy(false)
    }
  }

  return <View style={{ gap: space.lg }} ref={focus}>
    <Label>{s.grants}</Label>
    <Note>{s.grantNote}</Note>
    <Field label={s.username} value={name} icon={AtSign} symbol="at"
      autoCapitalize="none" autoCorrect={false} autoComplete="off" spellCheck={false}
      returnKeyType="search" editable={!busy} onSubmitEditing={() => void lookup()}
      onChangeText={value => { setName(value); setFound(undefined); fail('') }} />
    <Action label={ru.find} busy={busy} disabled={!name.trim()} onPress={() => void lookup()} />
    {!!error && <Notice text={error} />}
    {found ? <>
      <GrantEditor key={found.account_id} profile={found} />
      <Action secondary label={s.clear} onPress={() => { setName(''); setFound(undefined) }} />
    </> : <>
      <Separator />
      <Pages query={query}>{row => <ListRow key={row.account_id} label={'@' + row.username} disclosure
        disabled={busy} subtitle={row.enabled ? s.available(row.available, row.quota) : s.inactive}
        onPress={() => void lookup(row)} />}</Pages>
    </>}
  </View>
}
