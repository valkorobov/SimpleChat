import { AtSign, Eye, EyeOff, Fingerprint, Globe, KeyRound, LockKeyhole, MessagesSquare, UserRound } from 'lucide-react-native'
import { useEffect, useRef, useState, type ComponentRef } from 'react'
import {
  AppState, Keyboard, Platform, Pressable, ScrollView, StyleSheet, type TextInput,
  useWindowDimensions, View, type TextInputProps,
} from 'react-native'
import { api, ApiError, type Registration, type LoginApproval } from '../api/transport'
import { passkeyLogin } from '../api/factors'
import { isIOS } from '../platform/apple'
import { server } from '../platform/credentials'
import type { RegistrationLink } from '../platform/invitePath'
import { getPasskeyNotice } from '../platform/passkeys'
import { username, validDisplayName } from '../sync/profile'
import { Action, AppText, Field as FormField, IconButton, ListRow, Notice, Separator } from '../ui/controls'
import { FormScroll } from '../ui/FormScroll'
import { layout, space, target } from '../ui/metrics'
import { Panel, SymbolIcon } from '../ui/platform'
import { PhoneSheet, useSheetForm } from '../ui/Sheet'
import { ru } from '../ui/strings'
import { useTheme } from '../ui/theme'
import { ThemeSwitch } from '../ui/ThemeSwitch'
import { usePageTitle } from '../ui/usePageTitle'
import { access as s } from './accessStrings'
import { errors as keyErrors, factors, factorError } from './factors/strings'
import { Field as CodeField } from './factors/Verify'
import { Section } from './groups/controls'
import { SettingsGroup } from './settings/Group'
import { RecoveryAccess } from './recovery'
import { WaitForApproval } from './approvals/WaitForApproval'

type Field = Exclude<keyof Registration, 'invite_id'>
type Problem = { field?: Field; message: string }
const credentials: Field[] = ['login', 'password']
const registration: Field[] = ['code', ...credentials, 'username', 'display_name']
const icons = { code: KeyRound, login: UserRound, password: LockKeyhole, username: AtSign, display_name: UserRound }
const symbols = { code: 'key', login: 'person', password: 'lock', username: 'at', display_name: 'person' } as const
const errors = {
  invalid_invite: 'code', invalid_login: 'login', login_taken: 'login', invalid_password: 'password',
  invalid_username: 'username', username_taken: 'username', invalid_display_name: 'display_name',
} as const

function problem(error: unknown): Problem {
  if (error instanceof ApiError) {
    if (Object.hasOwn(errors, error.code)) {
      const key = error.code as keyof typeof errors
      return { field: errors[key], message: s[key] }
    }
    if (error.code === 'invalid_credentials') return { message: s.invalid_credentials }
    if (error.code === 'invalid_totp' || error.code === 'totp_reused') return { message: factorError(error) }
    if (error.status === 429) return { message: s.limited }
    if (error.status === 403) return { message: s.origin }
    if (error.code === 'api_url_missing') return { message: ru.urlMissing }
    if (error.code === 'invalid_session_response') return { message: s.session }
    if (error.code === 'secure_storage_failed') return { message: ru.secureStorage }
    if (error.code === 'network_error') {
      return { message: isIOS ? ru.iosConnection : s.network }
    }
    if (error.status >= 400) return { message: s.server(error.status) }
  }
  return { message: s.failure }
}

function validate(data: Registration, register: boolean): Problem | undefined {
  const name = /^[a-zA-Z0-9_]{4,32}$/
  if (register && (!data.code || [...data.code].length > 128)) {
    return { field: 'code', message: s.invalid_invite }
  }
  if (!name.test(data.login)) return { field: 'login', message: s.invalid_login }
  const length = [...data.password].length
  if (length < 12 || length > 128) return { field: 'password', message: s.invalid_password }
  if (!register) return
  if (!username(data.username)) return { field: 'username', message: s.invalid_username }
  if (!validDisplayName(data.display_name)) {
    return { field: 'display_name', message: s.invalid_display_name }
  }
}

function autofill(field: Field, register: boolean): TextInputProps['autoComplete'] {
  if (field === 'login') return 'username'
  if (field === 'password') return register ? 'new-password' : 'current-password'
  if (field === 'display_name') return 'name'
  return 'off'
}

function ServerForm({ origin, done }: { origin?: string; done: (value: string) => void }) {
  const [value, setValue] = useState(origin ?? '')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  async function save() {
    if (busy) return
    setBusy(true)
    try {
      const selected = await server.select(value)
      Keyboard.dismiss()
      done(selected)
    } catch (reason) {
      setError(problem(reason).message)
      setBusy(false)
    }
  }
  return <View style={{ gap: space.lg }}>
    <SettingsGroup title="Адрес сервера"
      note="Введите адрес сайта SimpleChat без пути /v1. Используйте только сервер, которому доверяете.">
      <FormField inset confirmation icon={Globe} symbol="globe" accessibilityLabel="Адрес сервера"
        placeholder="https://chat.example.com" inputMode="url" autoCapitalize="none" autoCorrect={false}
        autoComplete="off" spellCheck={false} clearButtonMode="while-editing" returnKeyType="done"
        value={value} editable={!busy} invalid={!!error} accessibilityHint={error || undefined}
        onChangeText={text => { setValue(text); setError('') }} onSubmitEditing={save} />
    </SettingsGroup>
    {!!error && <Notice text={error} />}
    <Action confirmation label={origin ? 'Сохранить' : 'Продолжить'} onPress={save} busy={busy} />
  </View>
}

export function Access({ link, dismissLink }: { link?: RegistrationLink; dismissLink: () => void }) {
  const { colors } = useTheme()
  const { width, height } = useWindowDimensions()
  const wide = width >= 520
  const short = height < 660
  const [origin, setOrigin] = useState(() => server?.current())
  const [page, setPage] = useState<'join' | 'recover' | 'server' | undefined>(() =>
    link && (isIOS && origin !== link.origin ? 'server' : 'join'))
  const register = page === 'join'
  const recover = page === 'recover'
  const heading = recover ? s.recover : register ? s.join : s.signIn
  usePageTitle(heading)
  const [approval, setApproval] = useState<LoginApproval>()
  const [hidden, setHidden] = useState(false)
  useEffect(() => {
    if (!isIOS) return
    const sub = AppState.addEventListener('change', state => setHidden(state !== 'active'))
    return () => sub.remove()
  }, [])
  if (isIOS) {
    const close = () => link ? dismissLink() : setPage(undefined)
    const open = (next: typeof page) => { Keyboard.dismiss(); setPage(next) }
    const saved = (value: string) => {
      setOrigin(value)
      if (link?.origin === value) setPage('join')
      else close()
    }
    return <View style={{ flex: 1, backgroundColor: colors.canvas }}>
      <FormScroll key={approval ? 'pending' : 'sign-in'} keyboardDismissMode="interactive" style={{ flex: 1 }}
        accessibilityElementsHidden={!!page || hidden}
        contentContainerStyle={[styles.page, { paddingTop: 76, paddingBottom: space.xxl }]}>
        <View style={[styles.panel, { gap: space.xxl }]}>
          <View style={{ alignItems: 'center', gap: space.sm }}>
            <View style={[styles.phoneLogo, { backgroundColor: colors.text }]}>
              <SymbolIcon icon={MessagesSquare} symbol="bubble.left.and.bubble.right.fill" size={35} color={colors.canvas} />
            </View>
            <AppText accessibilityRole="header" dynamicTypeRamp="largeTitle" style={styles.phoneTitle}>{s.brand}</AppText>
          </View>
          {!origin ? <ServerForm done={saved} /> :
            approval ? <WaitForApproval pending={approval} back={() => setApproval(undefined)} /> :
            <AccessForm key={origin} register={false} pending={setApproval}
              serverRow={{ host: new URL(origin).host, edit: () => open('server') }}
              toggle={() => open('join')} recover={() => open('recover')} />}
        </View>
      </FormScroll>
      <View style={styles.theme}><Panel floating><ThemeSwitch /></Panel></View>
      {page && <PhoneSheet size={page === 'server' ? 'medium' : 'large'} hidden={hidden} back={close} close={close}
        pages={[page === 'server' ? { key: page, title: 'Сервер', content: <View style={{ gap: space.md }}>
          {link && <Notice text={s.inviteServer(link.origin)} />}
          <ServerForm origin={link?.origin ?? origin} done={saved} />
        </View> } :
          register ? { key: 'join', title: 'Регистрация',
          content: <AccessForm register link={link} toggle={close} recover={close} pending={setApproval} /> } :
          { key: 'recover', title: 'Восстановление', content: <RecoveryAccess onBack={close} /> }]} />}
    </View>
  }
  return (
    <ScrollView
      style={{ flex: 1, backgroundColor: colors.canvas }}
      automaticallyAdjustKeyboardInsets
      keyboardShouldPersistTaps="handled"
      contentContainerStyle={[styles.page, !wide && { paddingBottom: space.xxl },
        short && { paddingTop: 56, paddingBottom: space.lg }]}
    >
      <View role={Platform.OS === 'web' ? 'main' : undefined} style={[
        styles.panel,
        wide && { padding: short ? space.lg : 32, backgroundColor: colors.surface, borderWidth: 1, borderColor: colors.divider },
      ]}>
        <View style={styles.brand}>
          <View style={[styles.logo, { backgroundColor: colors.text }]}>
            <MessagesSquare aria-hidden color={colors.canvas} size={27} strokeWidth={2} />
          </View>
          <AppText dynamicTypeRamp="title1" style={styles.wordmark}>{s.brand}</AppText>
        </View>
        <AppText accessibilityRole="header" headingLevel={1} tone="secondary"
          style={[styles.heading, short && { marginTop: space.xs, marginBottom: space.lg }]}>
          {heading}
        </AppText>
        {approval ? <WaitForApproval pending={approval} back={() => setApproval(undefined)} /> :
          recover ? <RecoveryAccess onBack={() => setPage(undefined)} /> :
          <AccessForm key={register ? 'join' : 'login'} register={register} short={short} link={link}
            pending={setApproval} recover={() => setPage('recover')}
            toggle={() => link ? dismissLink() : setPage(register ? undefined : 'join')} />}
      </View>
      <View style={[styles.theme, short && { top: space.xs }]}><ThemeSwitch /></View>
    </ScrollView>
  )
}

function AccessForm({ register, toggle, recover, pending, serverRow, short, link }: {
  register: boolean; toggle: () => void; recover: () => void; pending: (approval: LoginApproval) => void
  link?: RegistrationLink
  short?: boolean
  serverRow?: { host: string; edit: () => void }
}) {
  const passkeyNotice = getPasskeyNotice()
  const [values, setValues] = useState<Registration>({
    code: '', login: '', password: '', username: '', display_name: '',
  })
  const [reveal, setReveal] = useState(false)
  const [issue, setIssue] = useState<Problem>()
  const [busy, setBusy] = useState(false)
  const [usingKey, setUsingKey] = useState(false)
  const [totp, setTotp] = useState<string>()
  const submitting = useRef(false)
  const inputs = useRef<Partial<Record<Field, ComponentRef<typeof TextInput> | null>>>({})
  const visible = register ? registration : credentials
  useSheetForm(register && isIOS ? {
    dirty: Object.values(values).some(Boolean), disabled: busy,
  } : undefined)
  useEffect(() => {
    if (!reveal || Platform.OS !== 'ios') return
    const sub = AppState.addEventListener('change', state => { if (state !== 'active') setReveal(false) })
    return () => sub.remove()
  }, [reveal])

  function report(error: Problem) {
    setIssue(error)
    const field = error.field
    if (field) requestAnimationFrame(() => inputs.current[field]?.focus())
  }

  async function submit() {
    if (submitting.current || (totp !== undefined && totp.length !== 6)) return
    const data = {
      login: values.login.trim(),
      password: values.password,
      code: values.code.trim(),
      username: username(values.username) ?? '',
      display_name: values.display_name.trim(),
    }
    const invalid = validate(data, register)
    if (invalid) return report(invalid)
    setIssue(undefined)
    setBusy(true)
    submitting.current = true
    try {
      if (register) await api.register(data, link)
      else {
        const result = await api.login({ login: data.login, password: data.password, totp })
        if ('request_id' in result) pending(result)
      }
    } catch (error) {
      submitting.current = false
      setBusy(false)
      if (!register && error instanceof ApiError && error.code === 'totp_required') {
        setReveal(false)
        return setTotp('')
      }
      if (totp !== undefined) setTotp('')
      if (register && error instanceof ApiError) {
        if (error.code === 'invite_server_changed') return report({ message: s.origin })
        if (error.code === 'network_error' || error.code === 'invalid_session_response' ||
          error.code === 'secure_storage_failed' || error.status >= 500) {
          return report({ message: s.registrationUnconfirmed })
        }
      }
      report(problem(error))
    }
  }

  async function loginKey() {
    if (submitting.current) return
    submitting.current = true
    setBusy(true)
    setUsingKey(true)
    setIssue(undefined)
    try {
      const result = await passkeyLogin()
      if ('request_id' in result) pending(result)
    }
    catch (error) { report({ message: factorError(error) }) }
    finally { submitting.current = false; setBusy(false); setUsingKey(false) }
  }

  const fields = visible.map((field, index) => {
    const next = visible[index + 1]
    const id = (isIOS && register ? 'join-' : 'access-') + field
    const password = field === 'password'
    const invalid = issue?.field === field
    const hint = register && (field === 'code' && link ? s.inviteCode :
      field === 'login' ? s.privateLogin : field === 'username' ? s.publicName : undefined)
    const placeholder = register && password ? s.createPassword :
      register && field === 'login' ? s.createLogin : s.placeholders[field]
    return (
      <View key={field} style={styles.group}>
        {(!isIOS || register) && <AppText variant="callout" style={styles.label}
          onPress={Platform.OS === 'web' ? undefined : () => inputs.current[field]?.focus()}>
          {Platform.OS === 'web' ? <label htmlFor={id}>{s.labels[field]}</label> : s.labels[field]}
        </AppText>}
        <FormField
          ref={node => { inputs.current[field] = node }}
          nativeID={id}
          inset={isIOS && !register}
          confirmation={!next}
          icon={icons[field]}
          symbol={symbols[field]}
          invalid={invalid}
          aria-describedby={invalid || hint ? id + '-help' : undefined}
          accessibilityLabel={Platform.OS === 'web' ? undefined : s.labels[field]}
          accessibilityHint={invalid ? issue.message : hint || undefined}
          autoComplete={autofill(field, register)}
          autoCapitalize={field === 'display_name' ? 'words' : 'none'}
          autoCorrect={false}
          spellCheck={false}
          secureTextEntry={password && !reveal}
          editable={!busy}
          returnKeyType={next ? 'next' : 'done'}
          submitBehavior={next ? 'submit' : 'blurAndSubmit'}
          onSubmitEditing={() => next ? inputs.current[next]?.focus() : void submit()}
          placeholder={isIOS && !register ? s.labels[field] : placeholder}
          value={values[field]}
          onChangeText={value => {
            setValues(old => ({ ...old, [field]: value }))
            setTotp(undefined)
            if (issue && (!issue.field || invalid)) setIssue(undefined)
          }}
          trailing={password && <IconButton label={reveal ? s.hide : s.reveal}
            icon={reveal ? EyeOff : Eye} symbol={reveal ? 'eye.slash' : 'eye'} onPress={() => setReveal(!reveal)} />}
        />
        {invalid ? <Notice nativeID={id + '-help'} text={issue.message} />
          : hint ? <AppText nativeID={id + '-help'} variant="caption" tone="secondary">{hint}</AppText> : null}
      </View>
    )
  })
  if (isIOS) {
    const submitButton = <Action confirmation label={register ? s.register : s.login} onPress={submit} busy={busy && !usingKey}
      disabled={usingKey || (totp !== undefined && totp.length !== 6)} />
    const feedback = issue && !issue.field && <Notice text={issue.message} />
    if (totp !== undefined) return <View style={{ gap: space.lg }}>
      <AppText accessibilityRole="header" variant="title">Подтвердите вход</AppText>
      <AppText variant="callout" tone="secondary">{s.totp}</AppText>
      <CodeField label={factors.code} type="code" value={totp} set={setTotp} disabled={busy} onSubmit={submit} />
      {feedback}
      {submitButton}
      <ListRow action label={s.back} disabled={busy} onPress={() => { setTotp(undefined); setIssue(undefined) }} />
    </View>
    if (register) return <View style={{ gap: space.lg }}>
      <AppText variant="headline" accessibilityRole="header">Данные для входа</AppText>
      {fields.slice(0, 3)}
      <AppText variant="headline" accessibilityRole="header" style={{ marginTop: space.sm }}>Профиль для общения</AppText>
      {fields.slice(3)}
      {feedback}
      {submitButton}
    </View>
    return <View style={{ gap: space.lg }}>
      <SettingsGroup title={s.signIn}>
        {serverRow && <ListRow label="Сервер" value={serverRow.host}
          icon={Globe} symbol="globe" disclosure disabled={busy} onPress={serverRow.edit} />}
        {fields[0]}
        {fields[1]}
      </SettingsGroup>
      {feedback}
      {submitButton}
      <View style={{ alignItems: 'center' }}>
        <ListRow label={s.passkeyLogin} onPress={loginKey} busy={usingKey} action disabled={busy || !!passkeyNotice}
          icon={Fingerprint} symbol="person.badge.key" />
        {passkeyNotice && <AppText variant="caption" tone="secondary" style={styles.center}>
          {passkeyNotice === 'passkey_local' ? 'Для входа по ключу нужен связанный домен. На этом сервере войдите по паролю.' : keyErrors[passkeyNotice]}
        </AppText>}
      </View>
      <Section>
        <ListRow label={s.recover} icon={LockKeyhole} symbol="lock.open" disabled={busy} disclosure onPress={recover} />
        <View style={{ paddingLeft: 44 }}><Separator /></View>
        <ListRow label={s.invite} icon={KeyRound} symbol="envelope" disabled={busy} disclosure onPress={toggle} />
      </Section>
    </View>
  }
  const body = (
    <View style={[styles.form, { gap: short ? space.sm : register ? space.md : space.lg }]}>
      {fields}
      {totp !== undefined && <>
        <AppText variant="callout" tone="secondary">{s.totp}</AppText>
        <CodeField label={factors.code} type="code" value={totp} set={setTotp} disabled={busy} onSubmit={submit} />
      </>}
      {issue && !issue.field && <Notice text={issue.message} />}
      <View style={{ marginTop: space.sm }}>
        <Action label={register ? s.register : s.login} onPress={submit} busy={busy && !usingKey}
          disabled={usingKey || (totp !== undefined && totp.length !== 6)} />
      </View>
      {!register && <Action secondary label={s.passkeyLogin} onPress={loginKey} busy={usingKey} disabled={busy}
        icon={Fingerprint} symbol="person.badge.key" />}
      {!register && <Pressable accessibilityRole="button" disabled={busy} onPress={recover} style={styles.switch}>
        <AppText tone={busy ? 'onDisabled' : 'accent'} style={styles.link}>{s.recover}</AppText>
      </Pressable>}
      <Pressable accessibilityRole="button" disabled={busy} onPress={toggle} style={styles.switch}>
        <AppText tone={busy ? 'onDisabled' : 'accent'} style={styles.link}>{register ? s.back : s.invite}</AppText>
      </Pressable>
    </View>
  )
  if (Platform.OS !== 'web') return body
  return <form onSubmit={event => { event.preventDefault(); void submit() }}>{body}</form>
}

const styles = StyleSheet.create({
  phoneLogo: { width: 70, height: 70, borderRadius: 19, alignItems: 'center', justifyContent: 'center' },
  phoneTitle: { fontWeight: '700', fontSize: 34, lineHeight: 41, letterSpacing: -0.8, textAlign: 'center' },
  center: { textAlign: 'center', paddingHorizontal: space.md },
  page: { flexGrow: 1, alignItems: 'center', justifyContent: 'center', paddingHorizontal: space.xl, paddingVertical: 72 },
  panel: { width: '100%', maxWidth: 440, borderRadius: 24 },
  brand: { ...layout.row, justifyContent: 'center' },
  logo: { width: 48, height: 48, alignItems: 'center', justifyContent: 'center', borderRadius: 15 },
  wordmark: { fontWeight: '700', fontSize: 28, lineHeight: 34, letterSpacing: -1, flexShrink: 1 },
  heading: { textAlign: 'center', marginTop: space.md, marginBottom: space.xxl },
  theme: { position: 'absolute', top: space.lg, right: space.lg },
  form: { width: '100%' },
  group: { gap: space.sm },
  label: { fontWeight: '600', alignSelf: 'flex-start' },
  switch: { minHeight: target, alignItems: 'center', justifyContent: 'center' },
  link: { textAlign: 'center', textDecorationLine: 'underline' },
})
