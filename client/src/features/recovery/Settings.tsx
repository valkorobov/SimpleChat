import { useQuery } from '@tanstack/react-query'
import { Ban, Check, KeyRound, RefreshCw, ShieldCheck, Undo2, UserPlus, X } from 'lucide-react-native'
import { useState } from 'react'
import { View } from 'react-native'
import { findProfile, type Profile } from '../../api/chat'
import type { Proof } from '../../api/factors'
import { recoverySettings, type Codes, type RequestInfo } from '../../api/recovery'
import { Action } from '../../ui/controls'
import { useChats } from '../chatContext'
import { useFactors, Verify } from '../factors/Verify'
import { unlockTime } from '../devices/strings'
import { Label, LoadState, Note, Option, Person } from '../groups/controls'
import { approveDevice, CodesList, Input, methods, Phrase, purposes, useTask, when } from './common'

type CheckIdentity = {
  action: 'recovery_codes' | 'recovery_vote' | 'recovery_contact'
  target?: string
  description: string
  submit: (proof: Proof) => Promise<void>
}

function Request({ item }: { item: RequestInfo }) {
  return <>
    <Label>{purposes[item.purpose]}</Label>
    <Note>{methods[item.method]} · {when(item.created_at)}</Note>
    <Phrase request={item} />
    {item.ready_at && <Note>Можно продолжить с {when(item.ready_at)}</Note>}
  </>
}

export function RecoverySettings() {
  const { session: { session_id: sessionId, profile } } = useChats()
  const service = recoverySettings(sessionId)
  const factors = useFactors()
  const restricted = !factors.data || !!factors.data.restricted_until
  const { data, isPending, refetch } = useQuery({
    queryKey: ['security', sessionId, 'recovery'], queryFn: ({ signal }) => service.overview(signal),
    retry: false, gcTime: 0, networkMode: 'always',
  })
  const [verify, setVerify] = useState<CheckIdentity>()
  const [batch, setBatch] = useState<Codes>()
  const [saved, setSaved] = useState(false)
  const [name, setName] = useState('')
  const [found, setFound] = useState<Profile>()
  const task = useTask()
  if (!data) return <LoadState pending={isPending} retry={refetch} />

  if (verify) return <View style={{ gap: 12 }}>
    <Label>{verify.description}</Label>
    <Verify action={verify.action} target={verify.target} onConfirm={async proof => {
      await verify.submit(proof)
      setVerify(undefined)
      void refetch()
    }} />
    <Option label="Отмена" icon={X} onPress={() => setVerify(undefined)} />
  </View>

  if (batch) return <View style={{ gap: 10 }}>
    <CodesList codes={batch.codes} saved={saved} onChange={setSaved} />
    {task.feedback}
    <Action label="Активировать коды" busy={task.busy} disabled={!saved} onPress={() => task.run(async () => {
      await service.confirm(batch.batch_id)
      setBatch(undefined)
      setSaved(false)
      await Promise.all([refetch(), factors.refetch()])
    })} />
    <Option label="Отмена" disabled={task.busy} icon={X} onPress={() => { setBatch(undefined); setSaved(false) }} />
  </View>

  function contact(person: Profile, action: 'invite' | 'accept' | 'decline' | 'remove', label: string) {
    const target = person.account_id
    setVerify({
      action: 'recovery_contact', description: label + ' · @' + person.username, target,
      submit: async proof => {
        if (action === 'invite') {
          await service.invite(target, proof)
          setFound(undefined)
          setName('')
        } else await service.contact(target, action, proof)
      },
    })
  }

  const count = data.contacts.filter(person => person.accepted).length
  return <View style={{ gap: 14 }}>
    {task.feedback}
    {!!factors.data?.restricted_until && <Note>Изменения доступны с {unlockTime(factors.data.restricted_until)}. Подозрительную заявку можно отменить сейчас.</Note>}
    <Option icon={RefreshCw} label="Обновить заявки" disabled={task.busy} onPress={() => void refetch()} />
    {data.requests.map(item => <View key={item.request_id} style={{ gap: 8 }}>
      <Request item={item} />
      {item.method === 'device' && !item.ready_at && <Option label="Подтвердить на этом устройстве"
        icon={ShieldCheck} disabled={task.busy} confirmation="Сверьте фразу с устройством, где начали восстановление."
        onPress={() => task.run(async () => { await approveDevice(item.request_id); await refetch() })} />}
      <Option icon={Ban} danger label="Отменить заявку" confirmation="Прервать восстановление вашего аккаунта?"
        disabled={task.busy} onPress={() => task.run(async () => {
          await service.cancel(item.request_id)
          await refetch()
        })} />
    </View>)}
    {data.votes.map(item => <View key={item.request_id} style={{ gap: 8 }}>
      <Person person={item.owner} />
      <Request item={item} />
      <Note>Свяжитесь с владельцем лично или по знакомому номеру и сверьте фразу. Не запрашивайте коды и пароли.</Note>
      <Option disabled={restricted} icon={item.voted ? Undo2 : Check} label={item.voted ? 'Отозвать голос' : 'Подтвердить личность'}
        onPress={() => setVerify({
          action: 'recovery_vote', target: item.request_id,
          description: (item.voted ? 'Отозвать голос за @' : 'Подтвердить личность @') + item.owner.username + ' · ' + item.phrase,
          submit: proof => service.vote(item.request_id, item.voted ? 'withdraw' : 'approve', proof),
        })} />
    </View>)}
    <Label>Резервные коды</Label>
    <Note>{data.issued_at ? 'Осталось ' + data.remaining + ' из 10. Выпущены ' + when(data.issued_at)
      : 'Сохраните одноразовые коды на случай потери доступа к устройству.'}</Note>
    <Option disabled={restricted} icon={KeyRound} label={data.issued_at ? 'Заменить коды' : 'Получить коды'}
      onPress={() => setVerify({
        action: 'recovery_codes', description: data.issued_at
          ? 'Старые коды перестанут действовать после активации новых.' : 'Выпустить 10 резервных кодов',
        submit: async proof => setBatch(await service.issue(proof)),
      })} />

    <Label>Доверенные контакты · {count} из 3</Label>
    <Note>Когда все трое согласятся, два голоса позволят восстановить аккаунт через 24 часа.
      Выбирайте людей, которые могут независимо проверить вашу личность. Вдвоём они смогут одобрить чужую заявку.</Note>
    {data.contacts.map(person => <View key={person.account_id}>
      <Person person={person} subtitle={person.accepted ? 'Подтверждён' : 'Ждём ответа'} />
      <Option label="Удалить контакт" disabled={restricted} danger icon={X} onPress={() => contact(person, 'remove', 'Удалить контакт')} />
    </View>)}
    {!restricted && data.contacts.length < 3 && <>
      <Input label="Публичное имя контакта" placeholder="@username" value={name}
        editable={!task.busy} onChangeText={value => { setName(value); setFound(undefined); task.clear() }} />
      {found ? <>
        <Person person={found} />
        {found.account_id === profile.account_id || data.contacts.some(person => person.account_id === found.account_id)
          ? <Note>Выберите другого человека.</Note>
          : <Option label="Пригласить контакт" icon={UserPlus} onPress={() => contact(found, 'invite', 'Пригласить контакт')} />}
      </> : <Action label="Найти контакт" busy={task.busy} disabled={!name.trim()}
        onPress={() => task.run(async () => setFound(await findProfile(sessionId, name, new AbortController().signal)))} />}
    </>}
    {data.trusted_for.length > 0 && <Label>Вы в доверенных контактах</Label>}
    {data.trusted_for.map(person => <View key={person.account_id}>
      <Person person={person} subtitle={person.accepted ? 'Подтверждено' : 'Приглашение'} />
      {!person.accepted && <Option disabled={restricted} label="Принять приглашение" icon={Check}
        onPress={() => contact(person, 'accept', 'Принять приглашение')} />}
      <Option disabled={restricted} label={person.accepted ? 'Отказаться от роли' : 'Отклонить'} icon={X} danger
        onPress={() => contact(person, 'decline', 'Отказаться от роли')} />
    </View>)}
  </View>
}
