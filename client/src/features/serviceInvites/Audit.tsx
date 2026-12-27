import { UserRound, X } from 'lucide-react-native'
import { useState } from 'react'
import { View } from 'react-native'
import { serviceInvites } from '../../api/serviceInvites'
import { AppText, ListRow } from '../../ui/controls'
import { space } from '../../ui/metrics'
import { useChats } from '../chatContext'
import { Label, Option, Section } from '../groups/controls'
import { Filter, Pages } from './controls'
import { useInvitePages } from './queries'
import { auditText, date, s } from './strings'

type Person = { id: string; name: string }

export function Audit() {
  const { session } = useChats()
  const [action, choose] = useState<keyof typeof s.purposes>('all')
  const [actor, setActor] = useState<Person>()
  const [target, setTarget] = useState<Person>()
  const [selected, select] = useState<string>()
  const filter = { actor_id: actor?.id, target_id: target?.id, action: action === 'all' ? undefined : action }
  const query = useInvitePages(['audit', filter], serviceInvites(session.session_id).audit(filter))
  return <View style={{ gap: space.md }}>
    <Label>{s.audit}</Label>
    <Filter labels={s.purposes} selected={action} change={value => { choose(value); select(undefined) }} />
    {actor && <Option label={s.by + ' · ' + actor.name} icon={X} symbol="xmark" onPress={() => setActor(undefined)} />}
    {target && <Option label={s.target + ' · ' + target.name} icon={X} symbol="xmark" onPress={() => setTarget(undefined)} />}
    <Pages query={query}>{(row, index) => {
      const by = row.actor_username ? '@' + row.actor_username : row.actor_id ?? s.system
      const subject = row.target_username ? '@' + row.target_username : row.target_id
      const parties = subject && subject !== by ? by + ' → ' + subject : by
      const key = [row.created_at, row.action, row.invite_id, index].join('/')
      return <Section key={key}>
        <ListRow label={auditText(row)} subtitle={parties + ' · ' + date(row.created_at)}
          disclosure={selected !== key} onPress={() => select(selected === key ? undefined : key)} />
        {selected === key && <>
          {row.invite_id && <AppText selectable variant="callout">{row.invite_id}</AppText>}
          {row.actor_id && <Option icon={UserRound} symbol="person" label={s.by + ' · ' + by}
            onPress={() => { setActor({ id: row.actor_id!, name: by }); select(undefined) }} />}
          {row.target_id && subject && <Option icon={UserRound} symbol="person" label={s.target + ' · ' + subject}
            onPress={() => { setTarget({ id: row.target_id!, name: subject }); select(undefined) }} />}
        </>}
      </Section>
    }}</Pages>
  </View>
}
