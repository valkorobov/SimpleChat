import type { OwnProfile, ProfileUpdate } from '../api/profile'

export function username(value: string) {
  const name = value.trim().replace(/^@/, '')
  return /^[a-zA-Z0-9_]{4,32}$/.test(name) ? name.toLowerCase() : null
}

export function validDisplayName(value: string) {
  const trimmed = value.trim()
  return !!trimmed && [...trimmed].length <= 80 && !/[\u0000-\u001f\u007f\ud800-\udfff]/u.test(trimmed)
}

export function biography(value: string) {
  return value.replace(/\r\n?/g, '\n').trim() || null
}

export function validBio(value: string) {
  const bio = biography(value) ?? ''
  return [...bio].length <= 160 && !/[\u0000-\u0009\u000b-\u001f\u007f\ud800-\udfff]/u.test(bio)
}

export type ProfileDraft = {
  base: OwnProfile
  display_name: string
  bio: string
  username: string
}
export type Section = 'text' | 'username'

export function editProfile(base: OwnProfile): ProfileDraft {
  return { base, display_name: base.display_name, bio: base.bio ?? '', username: base.username }
}

export function changedFields(draft: ProfileDraft) {
  return {
    display_name: draft.display_name.trim() !== draft.base.display_name,
    bio: biography(draft.bio) !== draft.base.bio,
    username: username(draft.username) !== draft.base.username,
  }
}

// Rebase only after an explicit comparison or our own successful write.
// Untouched fields must follow the server, including concurrent edits.
export function keepEdits(draft: ProfileDraft, next: OwnProfile, saved?: Section) {
  const changed = changedFields(draft)
  const result = editProfile(next)
  if (saved !== 'text') {
    if (changed.display_name) result.display_name = draft.display_name
    if (changed.bio) result.bio = draft.bio
  }
  if (saved !== 'username' && changed.username) result.username = draft.username
  return result
}

export function profileUpdate(draft: ProfileDraft, section: Section): ProfileUpdate | undefined {
  const expected_version = draft.base.profile_version
  const changed = changedFields(draft)
  if (section === 'username') {
    const handle = username(draft.username)
    if (changed.username && handle) return { expected_version, username: handle }
    return
  }
  if (!(changed.display_name || changed.bio) || !validDisplayName(draft.display_name) || !validBio(draft.bio)) return
  return {
    expected_version,
    ...(changed.display_name && { display_name: draft.display_name.trim() }),
    ...(changed.bio && { bio: biography(draft.bio) }),
  }
}

// A lost PATCH response is reconciled with a fresh GET, never a blind retry.
export function applied(update: ProfileUpdate, current: OwnProfile) {
  return current.profile_version > update.expected_version &&
    (update.username === undefined || update.username === current.username) &&
    (update.display_name === undefined || update.display_name === current.display_name) &&
    (update.bio === undefined || update.bio === current.bio)
}
