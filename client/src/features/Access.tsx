import { AtSign, Eye, EyeOff, KeyRound, LockKeyhole, MessagesSquare, UserRound } from 'lucide-react-native'
import { useRef, useState, type ComponentRef } from 'react'
import {
  Platform, Pressable, ScrollView, StyleSheet, Text, TextInput,
  useWindowDimensions, View, type TextInputProps,
} from 'react-native'
import { api, ApiError, type Registration } from '../api/transport'
import { Action, IconButton } from '../ui/controls'
import { ru } from '../ui/strings'
import { useTheme } from '../ui/theme'
import { ThemeSwitch } from '../ui/ThemeSwitch'
import { access as s } from './accessStrings'

type Field = keyof Registration
type Problem = { field?: Field; message: string }
const credentials: Field[] = ['login', 'password']
const registration: Field[] = ['code', ...credentials, 'username', 'display_name']
const icons = { code: KeyRound, login: UserRound, password: LockKeyhole, username: AtSign, display_name: UserRound }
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
  return (
    <ScrollView
      style={{ flex: 1, backgroundColor: wide ? colors.canvas : colors.surface }}
      automaticallyAdjustKeyboardInsets
      keyboardShouldPersistTaps="handled"
      contentContainerStyle={[styles.page, !wide && { paddingBottom: 24 }]}
    >
      <View style={[
        styles.panel,
        wide && { padding: 32, backgroundColor: colors.surface, borderWidth: 1, borderColor: colors.divider },
      ]}>
        <View style={styles.brand}>
          <View style={[styles.logo, { backgroundColor: colors.accent }]}>
            <MessagesSquare color={colors.onAccent} size={27} strokeWidth={2} />
          </View>
          <Text style={[styles.wordmark, { color: colors.text }]}>{s.brand}</Text>
        </View>
        <Text accessibilityRole="header" style={[styles.heading, { color: colors.secondary }]}>
          {register ? s.join : s.signIn}
        </Text>
        <AccessForm key={register ? 'join' : 'login'} register={register} toggle={() => setRegister(!register)} />
      </View>
      <View style={styles.theme}><ThemeSwitch /></View>
    </ScrollView>
  )
}

function AccessForm({ register, toggle }: { register: boolean; toggle: () => void }) {
  const { colors } = useTheme()
  const [values, setValues] = useState<Registration>({
    code: '', login: '', password: '', username: '', display_name: '',
  })
  const [reveal, setReveal] = useState(false)
  const [issue, setIssue] = useState<Problem>()
  const [focus, setFocus] = useState<Field>()
  const [busy, setBusy] = useState(false)
  const submitting = useRef(false)
  const inputs = useRef<Partial<Record<Field, ComponentRef<typeof TextInput> | null>>>({})
  const visible = register ? registration : credentials

  function report(error: Problem) {
    setIssue(error)
    const field = error.field
    if (field) requestAnimationFrame(() => inputs.current[field]?.focus())
  }

  async function submit() {
    if (submitting.current) return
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
      else await api.login({ login: data.login, password: data.password })
    } catch (error) {
      submitting.current = false
      setBusy(false)
      report(problem(error))
    }
  }

  const body = (
    <View style={[styles.form, { gap: register ? 12 : 16 }]}>
      {visible.map((field, index) => {
        const next = visible[index + 1]
        const Icon = icons[field]
        const password = field === 'password'
        const invalid = issue?.field === field
        const hint = register && (field === 'login' ? s.privateLogin : field === 'username' ? s.publicName : undefined)
        const placeholder = register && password ? s.createPassword :
          register && field === 'login' ? s.createLogin : s.placeholders[field]
        return (
          <View key={field} style={styles.group}>
            <Text style={[styles.label, { color: colors.text }]} onPress={() => inputs.current[field]?.focus()}>
              {s.labels[field]}
            </Text>
            <View style={[
              styles.field, { borderColor: invalid ? colors.danger : colors.outline },
              focus === field && { outlineColor: colors.focus, outlineOffset: 2, outlineWidth: 2, outlineStyle: 'solid' },
            ]}>
              <Icon size={19} color={colors.secondary} />
              <TextInput
                ref={node => { inputs.current[field] = node }}
                nativeID={'access-' + field}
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
                onFocus={() => setFocus(field)}
                onBlur={() => setFocus(undefined)}
                placeholder={placeholder}
                placeholderTextColor={colors.secondary}
                value={values[field]}
                onChangeText={value => {
                  setValues(old => ({ ...old, [field]: value }))
                  if (issue && (!issue.field || invalid)) setIssue(undefined)
                }}
                style={[styles.input, { color: colors.text }, password && { paddingRight: 0 }]}
              />
              {password && (
                <IconButton
                  label={reveal ? s.hide : s.reveal}
                  icon={reveal ? EyeOff : Eye}
                  onPress={() => setReveal(!reveal)}
                />
              )}
            </View>
            {invalid ? (
              <Text accessibilityRole="alert" style={[styles.note, { color: colors.danger }]}>{issue.message}</Text>
            ) : hint ? <Text style={[styles.note, { color: colors.secondary }]}>{hint}</Text> : null}
          </View>
        )
      })}
      {issue && !issue.field && (
        <Text accessibilityRole="alert" style={[styles.note, { color: colors.danger }]}>{issue.message}</Text>
      )}
      <View style={{ marginTop: 8 }}>
        <Action label={register ? s.register : s.login} onPress={submit} busy={busy} />
      </View>
      <Pressable accessibilityRole="button" disabled={busy} onPress={toggle} style={styles.switch}>
        <Text style={[styles.link, { color: colors.accent }]}>{register ? s.back : s.invite}</Text>
      </Pressable>
    </View>
  )
  if (Platform.OS !== 'web') return body
  return <form onSubmit={event => { event.preventDefault(); void submit() }}>{body}</form>
}

const styles = StyleSheet.create({
  page: { flexGrow: 1, alignItems: 'center', justifyContent: 'center', paddingHorizontal: 20, paddingVertical: 72 },
  panel: { width: '100%', maxWidth: 440, borderRadius: 24 },
  brand: { flexDirection: 'row', justifyContent: 'center', alignItems: 'center', gap: 12 },
  logo: { width: 48, height: 48, alignItems: 'center', justifyContent: 'center', borderRadius: 15 },
  wordmark: { fontWeight: '700', fontSize: 28, lineHeight: 34, letterSpacing: -1, flexShrink: 1 },
  heading: { fontSize: 16, lineHeight: 22, textAlign: 'center', marginTop: 12, marginBottom: 24 },
  theme: { position: 'absolute', top: 16, right: 16 },
  form: { width: '100%' },
  group: { gap: 6 },
  label: { fontSize: 15, lineHeight: 20, fontWeight: '600', alignSelf: 'flex-start' },
  field: { flexDirection: 'row', alignItems: 'center', borderRadius: 12, borderWidth: 1, paddingLeft: 12, gap: 8 },
  input: { flex: 1, minWidth: 0, minHeight: 46, paddingVertical: 12, paddingRight: 12, fontSize: 16, outlineWidth: 0 },
  note: { fontSize: 13, lineHeight: 18 },
  switch: { minHeight: 44, alignItems: 'center', justifyContent: 'center' },
  link: { fontSize: 16, lineHeight: 22, textAlign: 'center', textDecorationLine: 'underline' },
})
