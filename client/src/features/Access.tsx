import { AtSign, Eye, EyeOff, Fingerprint, KeyRound, LockKeyhole, MessagesSquare, UserRound } from 'lucide-react-native'
import { useRef, useState, type ComponentRef } from 'react'
import {
  Platform, Pressable, ScrollView, StyleSheet, type TextInput,
  useWindowDimensions, View, type TextInputProps,
} from 'react-native'
import { api, ApiError, type Registration, type LoginApproval } from '../api/transport'
import { passkeyLogin } from '../api/factors'
import { Action, AppText, Field as FormField, IconButton, Notice } from '../ui/controls'
import { layout, space, target } from '../ui/metrics'
import { ru } from '../ui/strings'
import { useTheme } from '../ui/theme'
import { ThemeSwitch } from '../ui/ThemeSwitch'
import { access as s } from './accessStrings'
import { factors, factorError } from './factors/strings'
import { Field as CodeField } from './factors/Verify'
import { RecoveryAccess } from './recovery'
import { WaitForApproval } from './approvals/WaitForApproval'

type Field = keyof Registration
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
      return { message: __DEV__ && Platform.OS === 'ios' ? ru.iosConnection : s.network }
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
  if (!name.test(data.username)) return { field: 'username', message: s.invalid_username }
  if (!data.display_name || [...data.display_name].length > 80 || /[\u0000-\u001f\u007f]/.test(data.display_name)) {
    return { field: 'display_name', message: s.invalid_display_name }
  }
}

function autofill(field: Field, register: boolean): TextInputProps['autoComplete'] {
  if (field === 'login') return 'username'
  if (field === 'password') return register ? 'new-password' : 'current-password'
  if (field === 'display_name') return 'name'
  return 'off'
}

export function Access() {
  const { colors } = useTheme()
  const wide = useWindowDimensions().width >= 520
  const [register, setRegister] = useState(false)
  const [recover, setRecover] = useState(false)
  const [approval, setApproval] = useState<LoginApproval>()
  return (
    <ScrollView
      style={{ flex: 1, backgroundColor: wide ? colors.canvas : colors.surface }}
      automaticallyAdjustKeyboardInsets
      keyboardShouldPersistTaps="handled"
      contentContainerStyle={[styles.page, !wide && { paddingBottom: space.xxl }]}
    >
      <View style={[
        styles.panel,
        wide && { padding: 32, backgroundColor: colors.surface, borderWidth: 1, borderColor: colors.divider },
      ]}>
        <View style={styles.brand}>
          <View style={[styles.logo, { backgroundColor: colors.accent }]}>
            <MessagesSquare color={colors.onAccent} size={27} strokeWidth={2} />
          </View>
          <AppText dynamicTypeRamp="title1" style={styles.wordmark}>{s.brand}</AppText>
        </View>
        <AppText accessibilityRole="header" tone="secondary" style={styles.heading}>
          {recover ? s.recover : register ? s.join : s.signIn}
        </AppText>
        {approval ? <WaitForApproval pending={approval} back={() => setApproval(undefined)} /> :
          recover ? <RecoveryAccess onBack={() => setRecover(false)} /> :
          <AccessForm key={register ? 'join' : 'login'} register={register}
            pending={setApproval} recover={() => setRecover(true)} toggle={() => setRegister(!register)} />}
      </View>
      <View style={styles.theme}><ThemeSwitch /></View>
    </ScrollView>
  )
}

function AccessForm({ register, toggle, recover, pending }: {
  register: boolean; toggle: () => void; recover: () => void; pending: (approval: LoginApproval) => void
}) {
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
      username: values.username.trim().replace(/^@/, ''),
      display_name: values.display_name.trim(),
    }
    const invalid = validate(data, register)
    if (invalid) return report(invalid)
    setIssue(undefined)
    setBusy(true)
    submitting.current = true
    try {
      if (register) await api.register(data)
      else {
        const result = await api.login({ login: data.login, password: data.password, totp })
        if ('request_id' in result) pending(result)
      }
    } catch (error) {
      submitting.current = false
      setBusy(false)
      if (!register && error instanceof ApiError && error.code === 'totp_required') return setTotp('')
      if (totp !== undefined) setTotp('')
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

  const body = (
    <View style={[styles.form, { gap: register ? space.md : space.lg }]}>
      {visible.map((field, index) => {
        const next = visible[index + 1]
        const password = field === 'password'
        const invalid = issue?.field === field
        const hint = register && (field === 'login' ? s.privateLogin : field === 'username' ? s.publicName : undefined)
        const placeholder = register && password ? s.createPassword :
          register && field === 'login' ? s.createLogin : s.placeholders[field]
        return (
          <View key={field} style={styles.group}>
            <AppText variant="callout" style={styles.label} onPress={() => inputs.current[field]?.focus()}>
              {s.labels[field]}
            </AppText>
            <FormField
              ref={node => { inputs.current[field] = node }}
              nativeID={'access-' + field}
              icon={icons[field]}
              symbol={symbols[field]}
              invalid={invalid}
              accessibilityLabel={s.labels[field]}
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
              placeholder={placeholder}
              value={values[field]}
              onChangeText={value => {
                setValues(old => ({ ...old, [field]: value }))
                setTotp(undefined)
                if (issue && (!issue.field || invalid)) setIssue(undefined)
              }}
              trailing={password && <IconButton label={reveal ? s.hide : s.reveal}
                icon={reveal ? EyeOff : Eye} symbol={reveal ? 'eye.slash' : 'eye'} onPress={() => setReveal(!reveal)} />}
            />
            {invalid ? <Notice text={issue.message} />
              : hint ? <AppText variant="caption" tone="secondary">{hint}</AppText> : null}
          </View>
        )
      })}
      {totp !== undefined && <>
        <AppText variant="callout" tone="secondary">{s.totp}</AppText>
        <CodeField label={factors.code} type="code" value={totp} set={setTotp} disabled={busy} onSubmit={submit} />
      </>}
      {issue && !issue.field && <Notice text={issue.message} />}
      <View style={{ marginTop: space.sm }}>
        <Action label={register ? s.register : s.login} onPress={submit} busy={busy && !usingKey}
          disabled={usingKey || (totp !== undefined && totp.length !== 6)} />
      </View>
      {!register && <Action label={s.passkeyLogin} onPress={loginKey} busy={usingKey} disabled={busy}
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
