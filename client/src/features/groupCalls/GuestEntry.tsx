import { useEffect, useState } from 'react'
import { Linking, Platform } from 'react-native'
import { guestPass, previewRoom, roomConfig, roomError, type Invitation, type RoomConfig } from '../../api/groupCalls'
import { credentials } from '../../platform/credentials'
import { linkAddress, type RoomLink } from '../../platform/roomPath'
import { Action, Field, Loading, Notice } from '../../ui/controls'
import { Label, Note } from '../groups/controls'
import { audience, Frame } from './Frame'
import { Meeting } from './Meeting'

export function GuestEntry({ link, login, cancel }: { link: RoomLink; login: () => void; cancel: () => void }) {
  const [attempt, retry] = useState(0)
  const [controller] = useState(() => new AbortController())
  const [details, setDetails] = useState<{ config: RoomConfig; invite: Invitation }>()
  const [name, setName] = useState('')
  const [error, fail] = useState('')
  const [pending, setPending] = useState(false)
  const [guest, setGuest] = useState<string>()
  const web = Platform.OS === 'web'
  const matches = link.origin === credentials.origin()

  useEffect(() => {
    if (!matches) return
    const request = new AbortController()
    const { signal } = request
    fail('')
    void Promise.all([roomConfig(signal), previewRoom(link.code, signal)]).then(([config, invite]) => {
      if (signal.aborted) return
      if (config.enabled) setDetails({ config, invite })
      else fail('Групповые звонки временно недоступны.')
    }).catch(reason => { if (!signal.aborted) fail(roomError(reason)) })
    return () => request.abort()
  }, [attempt, matches, link])
  if (guest && details && web && matches) return <Meeting actor={{ guest }} entry={{ id: details.invite.id, link }}
    onClose={cancel} config={details.config} revision={0} />
  const allowed = details?.config.guests && details.invite.access === 'guests'
  const openBrowser = () => void Linking.openURL(linkAddress(link, true)).catch(() => fail('Не удалось открыть браузер.'))
  async function request() {
    if (!web || !allowed || link.origin !== credentials.origin() || pending) return
    setPending(true)
    fail('')
    try {
      const result = await guestPass(link.code, name.trim(), controller.signal)
      if (!controller.signal.aborted) setGuest(result.guest_token)
    } catch (reason) { if (!controller.signal.aborted) fail(roomError(reason)) }
    finally { setPending(false) }
  }
  return <Frame title="Групповой звонок" close={() => { controller.abort(); cancel() }}>
    {!matches ? <>
      <Notice text="Ссылка относится к другому серверу. Проверьте адрес при входе." />
      {!web && <Action label="Открыть в браузере" onPress={openBrowser} />}
    </> : !details && !error ? <Loading text="Проверяем приглашение…" /> : null}
    {details && <>
      <Label>{details.invite.state === 'pending' ? 'Звонок ещё не начался' :
        details.invite.media === 'video' ? 'Видеозвонок' : 'Голосовой звонок'}</Label>
      <Note>{audience[details.invite.access]}</Note>
      {allowed && (web ? <>
        <Field label="Ваше имя" accessibilityLabel="Ваше имя" value={name} onChangeText={setName}
          placeholder="Как вас представить?" maxLength={48} returnKeyType="done" />
        <Note>Участники увидят имя с пометкой «Гость». Вход подтверждает ведущий.</Note>
        <Action label="Продолжить как гость" disabled={!name.trim()} busy={pending} onPress={request} />
      </> : <Action label="Войти гостем в браузере" onPress={openBrowser} />)}
    </>}
    {!!error && <Notice text={error} />}
    {!details && !!error && <Action label="Повторить" onPress={() => retry(value => value + 1)} />}
    <Action label="Войти в SimpleChat" secondary={!!allowed} disabled={pending} onPress={login} />
  </Frame>
}
