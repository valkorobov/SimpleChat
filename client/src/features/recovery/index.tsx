import { ArrowLeft, Ban, Clock, KeyRound, RefreshCw, ShieldCheck, Smartphone, Users } from 'lucide-react-native'
import { useEffect, useState } from 'react'
import { Keyboard, View } from 'react-native'
import { startRecovery, submitStep, type Progress, type Setup } from '../../api/recovery'
import { isIOS } from '../../platform/apple'
import { getPasskeyNotice } from '../../platform/passkeys'
import { Action, ListRow } from '../../ui/controls'
import { useFormScroll } from '../../ui/FormScroll'
import { space } from '../../ui/metrics'
import { SheetDetail, useSheetForm } from '../../ui/Sheet'
import { errors } from '../factors/strings'
import { SettingsGroup } from '../settings/Group'
import { Label, Note, Option } from '../groups/controls'
import { approveDevice, Input, methods, Phrase, purposes, useTask, when } from './common'
import { forget, generate, pending, sign } from './keys'
import { envelope, type Method, type Pending, type Purpose, type Step } from './protocol'
import { SetupForm } from './SetupForm'

export { RecoverySettings } from './Settings'

async function submit<T>(id: string, action: Step, body = {}) {
  const signed = await envelope(id, action, body, bytes => sign(id, bytes))
  return submitStep<T>(id, action, signed)
}

function Request({ request, done, back }: { request: Pending; done: (success: boolean) => void; back: () => void }) {
  const passkeyNotice = getPasskeyNotice()
  const { request_id: id, method, purpose } = request
  const [code, setCode] = useState('')
  const [progress, setProgress] = useState<Progress>()
  const [setup, setSetup] = useState<Setup>()
  const task = useTask()
  const view = useFormScroll()?.view
  useSheetForm(setup && isIOS ? { dirty: true, disabled: task.busy } : undefined)
  useEffect(() => { if (setup) view?.current?.scrollTo({ y: 0, animated: false }) }, [setup, view])
  useEffect(() => {
    if (method === 'code' || setup || task.busy) return
    let active = true
    async function poll() {
      try {
        const status = await submit<Progress>(id, 'status')
        if (active) setProgress(status)
      } catch { /* Manual refresh below reports transport errors. */ }
    }
    void poll()
    const timer = setInterval(poll, 30_000)
    return () => { active = false; clearInterval(timer) }
  }, [id, method, setup, task.busy])

  async function close(success: boolean) {
    // The operation has already completed on the server. Never resubmit it on a storage error.
    try { await forget(id) } finally { done(success) }
  }
  return <View style={{ gap: 12 }}>
    <Label>{purposes[purpose]} · {methods[method]}</Label>
    {setup ? <SetupForm setup={setup} purpose={purpose} busy={task.busy} feedback={task.feedback}
      onFinish={prepare => task.run(async () => {
        await submit(id, 'finish', await prepare())
        await close(true)
      })} /> : <>
      <Phrase request={request} />
      {method === 'code' ? <>
        <Note>После проверки код будет использован, даже если вы отмените восстановление.</Note>
      </> : <>
        {method === 'device' ? <>
          <Note>Подтвердите заявку здесь или на доверенном устройстве в разделе «Восстановление доступа».
            Сверьте контрольную фразу на обоих устройствах.</Note>
          {!progress?.approved && passkeyNotice && <Note>{errors[passkeyNotice]}</Note>}
          {!progress?.approved && <Option label="Подтвердить на этом устройстве" icon={ShieldCheck} symbol="checkmark.shield"
            disabled={task.busy || !!passkeyNotice}
            onPress={() => task.run(async () => { await approveDevice(id); setProgress(await submit(id, 'status')) })} />}
        </> : <Note>Свяжитесь с доверенными контактами лично или по телефону. Сверьте фразу.
          После двух голосов из трёх нужно подождать 24 часа. Никому не сообщайте пароли и коды.</Note>}
        {progress?.approved ? <Label>Заявка подтверждена</Label> : progress?.ready_at
          ? <Label>Можно продолжить с {when(progress.ready_at)}</Label> : <Note>Ожидаем подтверждения.</Note>}
        <Option label="Обновить статус" icon={RefreshCw} disabled={task.busy}
          onPress={() => task.run(async () => setProgress(await submit(id, 'status')))} />
      </>}
      <Note>После подтверждения у вас будет до 15 минут на настройку входа. Оставьте это окно открытым.</Note>
      {method === 'code' && <Input confirmation label="Резервный код" secureTextEntry value={code}
        onChangeText={setCode} editable={!task.busy} />}
      {task.feedback}
      <Action confirmation label="Настроить вход" disabled={method === 'code' ? !code.trim() : !progress?.approved} busy={task.busy}
        onPress={() => task.run(async () => {
          setSetup(await submit(id, 'claim', method === 'code' ? { code: code.trim() } : {}))
          setCode('')
          if (isIOS) Keyboard.dismiss()
        })} />
      <Option icon={Clock} symbol="clock" label="Продолжить позже на этом устройстве" disabled={task.busy} onPress={back} />
    </>}
    <Option icon={Ban} symbol="nosign" danger label="Отменить заявку" disabled={task.busy}
      confirmation="Текущие способы входа сохранятся. Продолжить эту заявку будет нельзя."
      onPress={() => task.run(async () => {
        await submit(id, 'cancel')
        await close(false)
      })} />
  </View>
}

export function RecoveryAccess({ onBack }: { onBack: () => void }) {
  const [requests, setRequests] = useState<Pending[]>([])
  const [request, setRequest] = useState<Pending>()
  const [purpose, setPurpose] = useState<Purpose>('full')
  const [login, setLogin] = useState('')
  const [success, setSuccess] = useState<Purpose>()
  // Loading pending requests must not switch an already focused field to read-only mid-keystroke.
  const task = useTask(true)
  useEffect(() => {
    let active = true
    void task.run(async () => {
      const saved = await pending()
      if (active) setRequests(saved)
    })
    return () => { active = false }
  }, [])

  function start(method: Method) {
    if (isIOS) Keyboard.dismiss()
    void task.run(async () => {
      const key = await generate()
      const started = await startRecovery(login.trim(), method, purpose, key.public_key)
      const next = { ...started, method, purpose }
      await key.save(next)
      setLogin('')
      setRequests(items => [...items, next])
      setRequest(next)
    })
  }

  const detail = request && <Request request={request} back={onBack} done={completed => {
    if (completed) setSuccess(request.purpose)
    setRequests(items => items.filter(item => item.request_id !== request.request_id))
    setRequest(undefined)
  }} />
  if (detail && !isIOS) return detail
  if (success) return <View style={{ gap: 12 }}>
    <Label>Восстановление завершено</Label>
    {success === 'full'
      ? <Note>Войдите заново. Через 24 часа вы сможете снова добавить доверенное устройство и включить подтверждение входа.</Note>
      : <Note>Войдите заново. Если включено подтверждение входа, вам понадобится доверенное устройство.</Note>}
    <Note>Проверьте список доверенных контактов.</Note>
    <Action label="Перейти ко входу" onPress={onBack} />
  </View>

  const passkeyNotice = getPasskeyNotice()
  const unavailable = purpose === 'totp' && !!passkeyNotice
  const disabled = unavailable || task.busy || !login.trim()
  return <View style={{ gap: space.lg }}>
    {detail && <SheetDetail title="Заявка" back={() => setRequest(undefined)}>{detail}</SheetDetail>}
    {!isIOS && <Option icon={ArrowLeft} label="Вернуться ко входу" onPress={onBack} disabled={task.busy} />}
    {requests.map(item => <View key={item.request_id}>
      <Note>{purposes[item.purpose]} · {methods[item.method]} · до {when(item.expires_at)}</Note>
      <Option icon={Clock} symbol="clock" label={'Продолжить · ' + item.phrase} disabled={task.busy} onPress={() => setRequest(item)} />
    </View>)}
    <Note>Если вы можете войти обычным способом, войдите и обновите настройки безопасности.</Note>
    {isIOS ? <SettingsGroup title="Что нужно восстановить?">
      <ListRow label="Доступ к аккаунту" icon={KeyRound} symbol="key" checked={purpose === 'full'}
        disabled={task.busy} onPress={() => setPurpose('full')} />
      <ListRow label={purposes.totp} icon={Smartphone} symbol="number.square" checked={purpose === 'totp'}
        disabled={task.busy} onPress={() => setPurpose('totp')} />
    </SettingsGroup> : purpose === 'totp' && <Label>{purposes.totp}</Label>}
    {purpose === 'full'
      ? <Note>Прежние способы входа и ключи доверенных устройств перестанут действовать.
        Обязательное подтверждение входа отключится. После нового входа настройки безопасности будут ограничены на 24 часа.</Note>
      : <Note>Для замены TOTP понадобится действующий ключ доступа. Пароль, ключи, доверенные устройства и правила подтверждения входа сохранятся.
        Если для входа нужно подтверждение, а доступ к доверенным устройствам потерян, выберите полное восстановление.</Note>}
    <Note>Все сессии завершатся, а резервные коды будут заменены.</Note>
    {!isIOS && <Option icon={RefreshCw} label={purpose === 'full' ? purposes.totp : 'Полное восстановление'} disabled={task.busy}
      onPress={() => setPurpose(purpose === 'full' ? 'totp' : 'full')} />}
    <Label>Как подтвердить заявку?</Label>
    <Note>Выберите способ, который настроили заранее. Продолжить можно только на этом устройстве.</Note>
    {unavailable && passkeyNotice && <Note>{errors[passkeyNotice]}</Note>}
    <Input confirmation label="Приватный логин" autoComplete="username" value={login} onChangeText={setLogin}
      maxLength={128} editable={!task.busy} />
    {task.feedback}
    {isIOS ? <Action confirmation icon={KeyRound} symbol="key" label={methods.code} onPress={() => start('code')}
      disabled={disabled} /> : <Option icon={KeyRound} label={methods.code} onPress={() => start('code')} disabled={disabled} />}
    <SettingsGroup>
      <Option icon={Smartphone} symbol="iphone" label={methods.device} onPress={() => start('device')} disabled={disabled} />
      <Option icon={Users} symbol="person.2" label={methods.contacts} onPress={() => start('contacts')} disabled={disabled} />
    </SettingsGroup>
  </View>
}
