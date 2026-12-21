import { KeyRound, X } from 'lucide-react-native'
import { useEffect, useRef, useState } from 'react'
import { AppState, Text, View } from 'react-native'
import { approve, cancelApproval, claimApproval } from '../../api/approvals'
import { ApiError, type LoginApproval } from '../../api/transport'
import { isIOS } from '../../platform/apple'
import { getPasskeyNotice } from '../../platform/passkeys'
import { ru } from '../../ui/strings'
import { useTheme } from '../../ui/theme'
import { access } from '../accessStrings'
import { unlockTime } from '../devices/strings'
import { errors, factorError } from '../factors/strings'
import { ErrorText, Label, Note, Option } from '../groups/controls'

export function Phrase({ phrase }: { phrase: string }) {
  const { colors } = useTheme()
  return <View style={{ padding: 14, gap: 6, backgroundColor: isIOS ? colors.surface : colors.canvas, borderRadius: 12 }}>
    <Note>Контрольная фраза</Note>
    <Text selectable style={{ color: colors.text, fontSize: 18, fontWeight: '600' }}>{phrase}</Text>
  </View>
}

export function WaitForApproval({ pending, back }: { pending: LoginApproval; back: () => void }) {
  const passkeyNotice = getPasskeyNotice()
  const [closed, setClosed] = useState('')
  const [error, setError] = useState('')
  const [offline, setOffline] = useState(false)
  const [busy, setBusy] = useState(false)
  const [approved, setApproved] = useState(false)
  const working = useRef(false)
  useEffect(() => {
    if (closed) return
    const controller = new AbortController()
    const { signal } = controller
    async function poll() {
      if (working.current || signal.aborted || AppState.currentState !== 'active') return
      working.current = true
      try {
        await claimApproval(pending, signal)
      } catch (reason) {
        if (signal.aborted) return
        if (reason instanceof ApiError && ['approval_closed', 'approval_expired'].includes(reason.code)) {
          setClosed('Запрос отклонён или его срок истёк. Войдите заново.')
        } else if (reason instanceof ApiError && reason.code === 'secure_storage_failed') {
          // The server might already have consumed this one-time claim.
          setClosed(ru.secureStorage)
        } else if (reason instanceof ApiError && reason.code === 'invalid_session_response') {
          setClosed(access.session)
        } else setOffline(!(reason instanceof ApiError && reason.code === 'approval_pending'))
      } finally { working.current = false }
    }
    void poll()
    const timer = setInterval(poll, 3000)
    const listener = AppState.addEventListener('change', state => { if (state === 'active') void poll() })
    return () => { controller.abort(); clearInterval(timer); listener.remove() }
  }, [pending, closed])

  async function act(cancel: boolean) {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      if (cancel) {
        await cancelApproval(pending)
        back()
      } else {
        await approve(pending.request_id)
        setApproved(true)
      }
    } catch (reason) {
      if (reason instanceof ApiError && reason.code === 'approval_closed') setClosed(factorError(reason))
      else setError(factorError(reason))
    } finally { setBusy(false) }
  }
  if (closed) return <View style={{ gap: 12 }}>
    <ErrorText text={closed} />
    <Option icon={X} label={access.back} onPress={back} />
  </View>
  return <View style={{ gap: 14 }}>
    <Label>{approved ? 'Вход подтверждён' : 'Ждём подтверждения входа'}</Label>
    <Note>Откройте «Безопасность» на доверенном устройстве. На iPhone выберите «Доверенные устройства».
      Сверьте фразу и подтвердите вход до {unlockTime(pending.expires_at)}.</Note>
    <Phrase phrase={pending.phrase} />
    {offline && <Note>{ru.network}</Note>}
    {!!error && <ErrorText text={error} />}
    {!approved && passkeyNotice && <Note>{passkeyNotice === 'passkey_local'
      ? 'Подтвердите запрос в веб-версии с доверенным ключом.' : errors[passkeyNotice]}</Note>}
    {!approved && <Option label="Подтвердить на этом устройстве" icon={KeyRound} symbol="key" disabled={busy || !!passkeyNotice}
      confirmation="После подтверждения это устройство получит полный доступ к аккаунту без ожидания."
      onPress={() => act(false)} />}
    <Option label="Отменить вход" icon={X} disabled={busy} onPress={() => act(true)} />
    {(offline || !!error) && <Option label={access.back} icon={X} disabled={busy} onPress={back} />}
  </View>
}
