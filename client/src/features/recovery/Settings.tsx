import { useQuery } from '@tanstack/react-query'
import { Ban, Check, KeyRound, RefreshCw, ShieldCheck, Undo2, UserPlus, X } from 'lucide-react-native'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { View } from 'react-native'
import { findProfile, type Profile } from '../../api/chat'
import type { Proof } from '../../api/factors'
import { recoverySettings, type Codes, type RequestInfo } from '../../api/recovery'
import { ApiError } from '../../api/transport'
import { isIOS } from '../../platform/apple'
import { getPasskeyNotice } from '../../platform/passkeys'
import { useDialogBack, useStepFocus, useStepTrigger } from '../../ui/dialogStep'
import { Action, ActionGroup, ListRow, StatusText } from '../../ui/controls'
import { SheetDetail } from '../../ui/Sheet'
import { space } from '../../ui/metrics'
import { ru } from '../../ui/strings'
import { SettingsGroup } from '../settings/Group'
import { useChats } from '../chatContext'
import { useFactors, Verify } from '../factors/Verify'
import { errors } from '../factors/strings'
import { unlockTime } from '../devices/strings'
import { Label, LoadState, Note, Option, Person, Section } from '../groups/controls'
import { approveDevice, CodesList, Input, methods, Phrase, purposes, useTask, when } from './common'

type CheckIdentity = {
  action: 'recovery_codes' | 'recovery_vote' | 'recovery_contact'
  target?: string
  description: string
  submit: (proof: Proof) => Promise<void | Codes>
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
  const passkeyNotice = getPasskeyNotice()
  const service = recoverySettings(sessionId)
  const factors = useFactors()
  const restricted = !factors.data || !!factors.data.restricted_until
  const { data, isPending, refetch } = useQuery({
    queryKey: ['security', sessionId, 'recovery'], queryFn: ({ signal }) => service.overview(signal),
    retry: false, gcTime: 0, networkMode: 'always',
  })
  const [verify, setVerify] = useState<CheckIdentity>()
  const activeCheck = useRef<CheckIdentity>(undefined)
  useLayoutEffect(() => {
    activeCheck.current = verify
    return () => { activeCheck.current = undefined }
  }, [verify])
  const [batch, setBatch] = useState<Codes>()
  const [saved, setSaved] = useState(false)
  const [name, setName] = useState('')
  const [found, setFound] = useState<Profile>()
  const [lookupError, setLookupError] = useState('')
  const task = useTask()
  const [adding, setAdding] = useState(false)
  const [activated, setActivated] = useState(false)
  const cancel = () => {
    setVerify(undefined)
    setBatch(undefined)
    setSaved(false)
    setAdding(false)
    task.clear()
  }
  const prompt = useStepFocus(verify ? 'verify' : batch && 'codes')
  const trigger = useStepTrigger(!!verify || !!batch)
  useDialogBack(!!verify || !!batch, () => { if (!task.busy) cancel() })
  useEffect(() => {
    if (restricted) {
      setBatch(undefined)
      setSaved(false)
      setVerify(undefined)
      setAdding(false)
    }
  }, [restricted])
  if (!data) return <LoadState loading="Загружаем способы восстановления" pending={isPending} retry={refetch} />

  const identity = verify && <View ref={prompt} style={{ gap: space.lg }}>
    <Label>{verify.description}</Label>
    <Verify action={verify.action} target={verify.target} onConfirm={async proof => {
      const issued = await verify.submit(proof)
      void refetch()
      // Going back while a request is in flight must not reopen an editor
      // or display recovery codes on top of a different operation.
      if (activeCheck.current !== verify) return
      if (issued) {
        setActivated(false)
        setBatch(issued)
      }
      setVerify(undefined)
      setAdding(false)
    }} />
    {!isIOS && <Option label="Отмена" icon={X} onPress={cancel} />}
  </View>

  const codes = batch && <View ref={prompt} style={{ gap: space.lg }}>
    <CodesList codes={batch.codes} saved={saved} onChange={setSaved} busy={task.busy} />
    {task.feedback}
    <Action label="Активировать коды" busy={task.busy} disabled={!saved} onPress={() => task.run(async () => {
      await service.confirm(batch.batch_id)
      setActivated(true)
      setBatch(undefined)
      setSaved(false)
      await Promise.all([refetch(), factors.refetch()])
    })} />
    {!isIOS && <Option label="Отмена" disabled={task.busy} icon={X} onPress={cancel} />}
  </View>

  if (!isIOS && (identity || codes)) return identity || codes

  function contact(person: Profile, action: 'invite' | 'accept' | 'decline' | 'remove', label: string) {
    const target = person.account_id
    return trigger(action + target, () => setVerify({
      action: 'recovery_contact', description: label + ' · @' + person.username, target,
      submit: async proof => {
        if (action === 'invite') {
          const verifyStep = activeCheck.current
          let current: Profile | undefined
          try {
            current = await findProfile(sessionId, person.username, new AbortController().signal)
          } catch (reason) {
            if (!(reason instanceof ApiError && reason.status === 404)) throw reason
          }
          if (activeCheck.current !== verifyStep) return
          if (current?.account_id !== target) {
            setFound(current)
            setLookupError(current ? ru.ownerChanged : ru.nameUnavailable)
            setVerify(undefined)
            return
          }
          await service.invite(target, proof)
          setLookupError('')
          setFound(undefined)
          setName('')
        } else await service.contact(target, action, proof)
      },
    }))
  }

  const count = data.contacts.filter(person => person.accepted).length
  const canAdd = !restricted && data.contacts.length < 3
  const search = <View style={{ gap: space.md }}>
    <Input confirmation label="Публичное имя контакта" placeholder="@username" value={name}
      editable={!task.busy} onChangeText={value => { setName(value); setFound(undefined); setLookupError(''); task.clear() }} />
    {!!lookupError && <Note>{lookupError}</Note>}
    {found ? <>
      <Person person={found} />
      {found.account_id === profile.account_id || data.contacts.some(person => person.account_id === found.account_id)
        ? <Note>Выберите другого человека.</Note>
        : <Option label="Пригласить контакт" icon={UserPlus} symbol="person.badge.plus" {...contact(found, 'invite', 'Пригласить контакт')} />}
    </> : <Action confirmation label="Найти контакт" busy={task.busy} disabled={!name.trim()}
      onPress={() => task.run(async () => {
        setLookupError('')
        setFound(await findProfile(sessionId, name, new AbortController().signal))
      })} />}
    {isIOS && task.feedback}
  </View>
  const detail = identity || codes || (adding && canAdd && search)
  return <View style={{ gap: space.lg }}>
    {detail && <SheetDetail title={identity ? 'Подтверждение' : codes ? 'Резервные коды' : 'Новый контакт'}
      back={cancel}>{detail}</SheetDetail>}
    {!detail && task.feedback}
    {factors.isError && <LoadState loading="Загружаем способы восстановления" pending={false} retry={factors.refetch} />}
    {!!factors.data?.restricted_until && <Note>Изменения доступны с {unlockTime(factors.data.restricted_until)}. Подозрительную заявку можно отменить сейчас.</Note>}
    {data.requests.map(item => <View key={item.request_id} style={{ gap: 8 }}>
      <Request item={item} />
      {item.method === 'device' && !item.ready_at && <>
        {passkeyNotice && <Note>{errors[passkeyNotice]}</Note>}
        <Option label="Подтвердить на этом устройстве" icon={ShieldCheck} symbol="checkmark.shield"
          disabled={task.busy || !!passkeyNotice} confirmation="Сверьте фразу с устройством, где начали восстановление."
          onPress={() => task.run(async () => { await approveDevice(item.request_id); await refetch() })} />
      </>}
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
        {...trigger('vote' + item.request_id, () => setVerify({
          action: 'recovery_vote', target: item.request_id,
          description: (item.voted ? 'Отозвать голос за @' : 'Подтвердить личность @') + item.owner.username + ' · ' + item.phrase,
          submit: proof => service.vote(item.request_id, item.voted ? 'withdraw' : 'approve', proof),
        }))} />
    </View>)}
    {activated && <StatusText variant="callout" tone="secondary">Новые резервные коды активированы.</StatusText>}
    <SettingsGroup title="Резервные коды" note={data.issued_at
      ? 'Осталось ' + data.remaining + ' из 10. Выпущены ' + when(data.issued_at)
      : 'Сохраните одноразовые коды на случай потери доступа к устройству.'}>
      <Option disabled={restricted} icon={KeyRound} symbol="key" label={data.issued_at ? 'Заменить коды' : 'Получить коды'}
        {...trigger('codes', () => setVerify({
          action: 'recovery_codes', description: data.issued_at
            ? 'Старые коды перестанут действовать после активации новых.' : 'Выпустить 10 резервных кодов',
          submit: service.issue,
        }))} />
    </SettingsGroup>
    <Label>Доверенные контакты · {count} из 3</Label>
    <Note>Когда все трое согласятся, два голоса позволят восстановить аккаунт через 24 часа.
      Выбирайте людей, которые могут независимо проверить вашу личность. Вдвоём они смогут одобрить чужую заявку.</Note>
    {data.contacts.map(person => <View key={person.account_id}>
      <Person person={person} subtitle={person.accepted ? 'Подтверждён' : 'Ждём ответа'} />
      <Option label="Удалить контакт" disabled={restricted} danger icon={X} {...contact(person, 'remove', 'Удалить контакт')} />
    </View>)}
    {canAdd && (isIOS ? <SettingsGroup>
      <ListRow label="Добавить контакт" icon={UserPlus} symbol="person.badge.plus" action disclosure
        onPress={() => { setName(''); setFound(undefined); setAdding(true) }} />
    </SettingsGroup> : search)}
    {data.trusted_for.length > 0 && <Label>Вы в доверенных контактах</Label>}
    {data.trusted_for.map(person => <View key={person.account_id}>
      <Person person={person} subtitle={person.accepted ? 'Подтверждено' : 'Приглашение'} />
      <ActionGroup>
        {!person.accepted && <Option disabled={restricted} label="Принять приглашение" icon={Check}
          {...contact(person, 'accept', 'Принять приглашение')} />}
        <Option disabled={restricted} label={person.accepted ? 'Отказаться от роли' : 'Отклонить'} icon={X} danger
          {...contact(person, 'decline', 'Отказаться от роли')} />
      </ActionGroup>
    </View>)}
    <Section><Option icon={RefreshCw} symbol="arrow.clockwise" label="Обновить заявки" disabled={task.busy}
      onPress={() => { void refetch(); void factors.refetch() }} /></Section>
  </View>
}
