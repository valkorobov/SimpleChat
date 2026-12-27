import { AtSign, Link, Trash2 } from 'lucide-react-native'
import { useState } from 'react'
import { View } from 'react-native'
import { profileLink } from '../../platform/profileLink'
import { biography, username, validBio, validDisplayName } from '../../sync/profile'
import { Avatar } from '../../ui/Avatar'
import { Action, AppText, Field, Loading, Notice, Separator, StatusText } from '../../ui/controls'
import { useDialogBack, useStepFocus } from '../../ui/dialogStep'
import { getCopyText } from '../../ui/interactions'
import { space } from '../../ui/metrics'
import { ru } from '../../ui/strings'
import { useChats } from '../chatContext'
import { Note, Option } from '../groups/controls'
import { AvatarEditor } from '../media/Picker'
import { SettingsGroup } from './Group'
import { useProfileExit } from './profileExit'
import { profileStrings as s } from './profileStrings'
import { useProfileEditor } from './useProfileEditor'

function CopyLink({ name }: { name: string }) {
  const [copied, setCopied] = useState<boolean>()
  const copy = getCopyText()
  const link = profileLink(name)
  return <View style={{ gap: space.xs }}>
    {copy && <Option label={s.copy} icon={Link} symbol="link"
      onPress={() => void copy(link).then(() => setCopied(true), () => setCopied(false))} />}
    {copied && <StatusText variant="callout">{s.copied}</StatusText>}
    {(!copy || copied === false) && <>
      <Note>{s.copyFailed}</Note>
      <AppText selectable>{link}</AppText>
    </>}
  </View>
}

export function PersonalProfile() {
  const { session: { profile }, avatar } = useChats()
  const editor = useProfileEditor()
  const { current, draft, changed, busy, editable, update, conflict, locked, review } = editor
  const { leaving, stay } = useProfileExit(editor.dirty)
  const name = draft && username(draft.username)
  const textChanged = changed?.display_name || changed?.bio
  const badName = !!draft && !validDisplayName(draft.display_name)
  const badBio = !!draft && !validBio(draft.bio)
  const deadline = current?.username_change_available_at
  const confirming = review && name && !conflict && current?.can_change_username && !deadline
  const prompt = useStepFocus(!!leaving)
  const confirmation = useStepFocus(!leaving && !!confirming)
  const compare = useStepFocus(!leaving && conflict)
  useDialogBack(!!confirming, editor.cancelReview)
  useDialogBack(!!leaving, stay)

  return <>
    {leaving && <View ref={prompt} style={{ gap: space.md }}>
      <AppText variant="headline">{ru.unsaved}</AppText>
      <Action label={ru.keepEditing} onPress={stay} />
      <Action label={ru.discard} danger onPress={leaving} />
    </View>}
    <View style={{ display: leaving ? 'none' : 'flex', gap: space.lg }}>
      <View style={{ alignItems: 'center', gap: space.xs }}>
        <Avatar name={profile.display_name} size={80} accountId={profile.account_id} revision={avatar} />
        <AppText variant="title" style={{ textAlign: 'center' }}>{profile.display_name}</AppText>
        <AppText tone="secondary">@{profile.username}</AppText>
      </View>
      <SettingsGroup note={s.privacy}>
        <AvatarEditor />
        {!!current && !!avatar && <Option icon={Trash2} symbol="trash" danger label={s.removeAvatar}
          disabled={!!busy} confirmation={s.removeConfirm} onPress={editor.clearAvatar} />}
        {!!current && <CopyLink key={profile.username} name={profile.username} />}
      </SettingsGroup>
      {editor.loading && <Loading text={s.loading} />}
      {conflict && current && <View ref={compare} style={{ gap: space.sm }}>
        <StatusText variant="headline">{s.conflict}</StatusText>
        <Note>{s.server}</Note>
        <AppText selectable>{current.display_name} (@{current.username})</AppText>
        <AppText selectable>{current.bio || s.emptyBio}</AppText>
        <Action secondary label={s.reload} onPress={editor.discard} />
        <Action label={s.keep} onPress={editor.keep} />
      </View>}
      {draft && <>
        {(current?.can_edit_profile || textChanged) ? <>
          <Field label={s.display} value={draft.display_name} invalid={badName} autoCapitalize="words"
            autoComplete="off" editable={editable && !!current?.can_edit_profile}
            onChangeText={display_name => update({ display_name })} />
          {badName && <Notice text={s.invalidName} />}
          <View style={{ gap: space.xs }}>
            <Field label={s.bio} value={draft.bio} multiline invalid={badBio} autoComplete="off"
              editable={editable && !!current?.can_edit_profile} onChangeText={bio => update({ bio })} />
            <AppText variant="caption" tone="secondary" style={{ textAlign: 'right' }}>
              {s.limit([...(biography(draft.bio) ?? '')].length)}
            </AppText>
            {badBio && <Notice text={s.invalidBio} />}
          </View>
          {textChanged && <Action label={s.save} busy={busy === 'text'} onPress={() => editor.submit('text')}
            disabled={locked || badName || badBio || !current?.can_edit_profile} />}
        </> : current?.bio && <AppText selectable>{current.bio}</AppText>}
        {(current?.can_change_username || changed?.username) && <>
          <Separator />
          <Field label={s.username} value={draft.username} icon={AtSign} symbol="at"
            autoCapitalize="none" autoCorrect={false} autoComplete="off" spellCheck={false} invalid={!name}
            editable={editable && !!current?.can_change_username && !deadline}
            onChangeText={value => update({ username: value.replace(/^@(?!@)/, '') })} />
          {!name && <Notice text={s.invalidUsername} />}
          {deadline ? <StatusText variant="callout">{s.cooldown(deadline)}</StatusText>
            : confirming && name && review ? <View ref={confirmation} style={{ gap: space.md }}>
              <AppText variant="headline">{s.review(profile.username, name)}</AppText>
              <AppText selectable>{profileLink(name)}</AppText>
              <AppText>{s.consequence}</AppText>
              <Note>{s.nextChange(review)}</Note>
              <Action secondary label={s.cancel} onPress={editor.cancelReview} />
              <Action label={s.confirm(name)} disabled={locked} onPress={() => editor.submit('username')} />
            </View> : <>
              <Note>{s.frequency}</Note>
              {changed?.username && <Action label={s.rename} busy={busy === 'username'}
                disabled={locked || !name || !current?.can_change_username} onPress={() => editor.submit('username')} />}
            </>}
        </>}
        {editor.dirty && !conflict && !confirming && <Action secondary label={s.cancel} disabled={!editable}
          onPress={editor.discard} />}
      </>}
      {editor.message && <StatusText>{editor.message}</StatusText>}
      {(editor.error || editor.needsCheck) && <Notice text={editor.error || s.unavailable} />}
      {editor.needsCheck && <Action label={s.recheck} busy={busy === 'check'} onPress={editor.refresh} />}
    </View>
  </>
}
