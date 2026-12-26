import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Ban, Check, KeyRound, ShieldCheck, X } from 'lucide-react-native'
import { useEffect, useState } from 'react'
import { View } from 'react-native'
import { approve, liftRestriction, listApprovals, rejectApproval, type Approval } from '../../api/approvals'
import { changeFactors, type Factors } from '../../api/factors'
import { isIOS } from '../../platform/apple'
import { getPasskeyNotice } from '../../platform/passkeys'
import { StatusText } from '../../ui/controls'
import { useDialogBack, useStepFocus, useStepTrigger } from '../../ui/dialogStep'
import { SheetDetail } from '../../ui/Sheet'
import { useTheme } from '../../ui/theme'
import { useChats } from '../chatContext'
import { localDate, unlockTime } from '../devices/strings'
import { Verify } from '../factors/Verify'
import { errors, factorError } from '../factors/strings'
import { ErrorText, Label, LoadState, Note, Option, Section } from '../groups/controls'
import { Phrase } from './WaitForApproval'

function Request({ item, done, start }: { item: Approval; done: (status: string) => void; start: () => void }) {
  const { colors } = useTheme()
  const { session: { session_id: id } } = useChats()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const passkeyNotice = getPasskeyNotice()
  const current = item.session_id === id
  async function decide(allow: boolean) {
    if (busy) return
    start()
    setBusy(true)
    setError('')
    try {
      if (allow) await approve(item.request_id, id)
      else await rejectApproval(id, item.request_id)
      done(allow ? 'Запрос подтверждён.' : 'Запрос отклонён.')
    } catch (reason) { setError(factorError(reason)) }
    finally { setBusy(false) }
  }
  return <View style={{ gap: 8, padding: 12, borderRadius: 12, borderWidth: 1, borderColor: colors.outline }}>
    <Label>{current ? 'Снять ограничения здесь' : item.session_id ? 'Снятие ограничений' : 'Запрос на вход'}</Label>
    <Note>{item.device_name} · {item.client === 'ios' ? 'iOS' : 'Web'} · {item.region || 'Регион неизвестен'}</Note>
    <Note>{localDate(item.created_at)} · до {unlockTime(item.expires_at)}</Note>
    <Phrase phrase={item.phrase} />
    <Note>Сверьте фразу с экраном входа. Никому её не сообщайте.</Note>
    {passkeyNotice && <Note>{errors[passkeyNotice]}</Note>}
    <Option icon={Check} symbol="checkmark" label="Подтвердить запрос" disabled={busy || !!passkeyNotice} onPress={() => decide(true)}
      confirmation="После подтверждения это устройство получит полный доступ к аккаунту без ожидания."
      confirmLabel="Подтвердить доверенным ключом" />
    <Option icon={Ban} symbol="nosign" label={current ? 'Отменить запрос' : 'Отклонить запрос'} disabled={busy}
      danger onPress={() => decide(false)} />
    {!!error && <ErrorText text={error} />}
  </View>
}

export function Approvals({ factors, restricted }: { factors: Factors; restricted: boolean }) {
  const { session: { session_id: id } } = useChats()
  const client = useQueryClient()
  const { data, isPending, refetch } = useQuery({
    queryKey: ['approvals', id], queryFn: ({ signal }) => listApprovals(id, signal), gcTime: 0,
    refetchInterval: 15_000, retry: false, networkMode: 'always',
  })
  const [edit, setEdit] = useState<'approval_enable' | 'approval_disable'>()
  const prompt = useStepFocus(edit)
  const trigger = useStepTrigger(!!edit)
  useDialogBack(!!edit, () => setEdit(undefined))
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const [error, setError] = useState('')
  function start() {
    setStatus('')
    setError('')
  }
  function done(message: string) {
    setEdit(undefined)
    setStatus(message)
    setError('')
    for (const resource of ['approvals', 'factors', 'devices', 'security']) {
      void client.invalidateQueries({ queryKey: [resource, id] })
    }
  }
  async function lift() {
    if (busy) return
    start()
    setBusy(true)
    try {
      await liftRestriction(id)
      done('Запрос отправлен. Подтвердите его доверенным ключом.')
    } catch (reason) { setError(factorError(reason)) }
    finally { setBusy(false) }
  }
  const trust = factors.keys.some(item => item.trusted)
  const available = !!data?.required || (trust && factors.codes_ready)
  useEffect(() => { if (!available || restricted) setEdit(undefined) }, [available, restricted])
  if (!data) return <LoadState loading="Загружаем запросы на вход" pending={isPending} retry={refetch} />
  const label = data.required ? 'Отключить подтверждение входа' : 'Включить подтверждение входа'
  return <View style={{ gap: 10 }}>
    <Label>Вход на новом устройстве</Label>
    <Note>{data.required ? 'Для входа нужен доверенный ключ.' :
      'Без одобрения на новом устройстве действуют ограничения в течение 24 часов.'}</Note>
    {!!status && <StatusText tone="accent">{status}</StatusText>}
    {!!error && <ErrorText text={error} />}
    {data.requests.map(item => <Request key={item.request_id} item={item} start={start} done={done} />)}
    {restricted && trust && !data.requests.some(item => item.session_id === id) &&
      <Option icon={KeyRound} label="Запросить снятие ограничений" disabled={busy} onPress={lift} />}
    {!available && <Note>Для обязательного подтверждения добавьте доверенное устройство и сохраните резервные коды.</Note>}
    {!restricted && available && (!edit || isIOS) && <Section>
      <Option label={label} icon={ShieldCheck} symbol="checkmark.shield" {...trigger('approval', () => {
        start()
        setEdit(data.required ? 'approval_disable' : 'approval_enable')
      })} />
    </Section>}
    {!restricted && available && edit && <SheetDetail title="Вход на устройстве" back={() => setEdit(undefined)}>
      <View ref={prompt} style={{ gap: 14 }}>
        <Label>{edit === 'approval_enable' ? 'Включение подтверждения' : 'Отключение подтверждения'}</Label>
        <Note>{edit === 'approval_enable' ?
          'Если вы потеряете доверенные устройства, для входа потребуется восстановление доступа.' :
          'Новые устройства смогут войти без одобрения. Первые 24 часа будут действовать ограничения.'}</Note>
        <Verify action={edit} onConfirm={async proof => {
          await changeFactors(id, { action: edit, proof })
          done('Порядок входа обновлён.')
        }} />
        {!isIOS && <Option label="Отмена" icon={X} onPress={() => setEdit(undefined)} />}
      </View>
    </SheetDetail>}
  </View>
}
