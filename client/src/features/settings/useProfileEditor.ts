import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { checkProfile, profileQuery, removeAvatar, saveProfile, type OwnProfile, type ProfileUpdate } from '../../api/profile'
import { ApiError } from '../../api/transport'
import {
  applied, changedFields, editProfile, keepEdits, profileUpdate, type ProfileDraft, type Section,
} from '../../sync/profile'
import { useChats } from '../chatContext'
import { profileStrings as s } from './profileStrings'

type Attempt = { draft: ProfileDraft; section: Section; body: ProfileUpdate }
type Operation = Section | 'avatar' | 'check'

export function useProfileEditor() {
  const { session: { session_id: id }, reloadChats } = useChats()
  const client = useQueryClient()
  const query = useQuery(profileQuery(id))
  const current = query.data
  const [editing, setDraft] = useState<ProfileDraft>()
  const [review, setReview] = useState<number>()
  const [pending, setPending] = useState<Attempt>()
  const [busy, setBusy] = useState<Operation>()
  const [error, fail] = useState('')
  const [message, notify] = useState('')
  const running = useRef<AbortController | null>(null)
  useEffect(() => () => running.current?.abort(), [])

  const draft = editing ?? (current ? editProfile(current) : undefined)
  const changed = draft && changedFields(draft)
  const dirty = !!changed && Object.values(changed).some(Boolean)
  const conflict = dirty && current && current.profile_version !== draft?.base.profile_version
  // Pristine forms can follow updates. A dirty form retains its base version
  // even when an unrelated field changed on another device.
  useEffect(() => {
    if (!current || !editing || current.profile_version === editing.base.profile_version) return
    if (!dirty) setDraft(undefined)
    setReview(undefined)
  }, [current, editing, dirty])

  function reset(next?: ProfileDraft) {
    setDraft(next)
    setReview(undefined)
    fail('')
    notify('')
  }

  function update(value: Partial<Omit<ProfileDraft, 'base'>>) {
    if (draft && !running.current && !pending) reset({ ...draft, ...value })
  }

  function finish(attempt: Attempt, profile: OwnProfile) {
    const next = keepEdits(attempt.draft, profile, attempt.section)
    reset(Object.values(changedFields(next)).some(Boolean) ? next : undefined)
    notify(attempt.section === 'username' ? s.changed : s.saved)
    reloadChats()
  }

  async function check(signal: AbortSignal, attempt?: Attempt) {
    try {
      const profile = await checkProfile(client, id)
      if (signal.aborted) return
      if (!profile) throw new Error()
      setPending(undefined)
      if (!attempt) return
      if (applied(attempt.body, profile)) finish(attempt, profile)
      else if (profile.profile_version === attempt.body.expected_version) fail(s.notSaved)
    } catch {
      if (signal.aborted) return
      setPending(attempt)
      fail(attempt ? s.unknown : s.unavailable)
    }
  }

  async function run(operation: Operation, work: (signal: AbortSignal) => Promise<void>) {
    if (running.current) return
    const controller = running.current = new AbortController()
    setBusy(operation)
    setReview(undefined)
    fail('')
    notify('')
    try { await work(controller.signal) }
    finally {
      running.current = null
      if (!controller.signal.aborted) setBusy(undefined)
    }
  }

  const locked = !!busy || !!pending || !!conflict || query.isError
  function submit(section: Section) {
    if (!current || !draft || locked) return
    const body = profileUpdate(draft, section)
    if (!body) return
    if (section === 'text' && !current.can_edit_profile) return
    if (section === 'username') {
      if (!current.can_change_username || current.username_change_available_at) return
      if (!review) return setReview(Date.now())
    }
    const attempt = { draft, section, body }
    void run(section, async signal => {
      try {
        const result = await saveProfile(client, id, body, signal)
        if (!signal.aborted) finish(attempt, result)
      } catch (reason) {
        if (signal.aborted) return
        if (!(reason instanceof ApiError) || !reason.status || reason.status >= 500 ||
            reason.code === 'stale_profile' || (reason.code === 'profile_conflict' && !reason.profile)) {
          return check(signal, attempt)
        }
        if (reason.code === 'profile_conflict' || reason.usernameChangeAvailableAt) return
        if (reason.code === 'username_taken') return fail(s.taken)
        if (reason.code === 'invalid_username') return fail(s.invalidUsername)
        if (reason.code === 'invalid_display_name') return fail(s.invalidName)
        if (reason.code === 'invalid_bio') return fail(s.invalidBio)
        if (reason.status === 403) {
          fail(s.forbidden)
          reloadChats()
          return
        }
        fail(s.rejected)
      }
    })
  }

  function clearAvatar() {
    void run('avatar', async signal => {
      try {
        await removeAvatar(id, signal)
        if (!signal.aborted) notify(s.removed)
      } catch { if (!signal.aborted) fail(s.removeFailed) }
      finally { if (!signal.aborted) reloadChats() }
    })
  }

  return {
    current, draft, changed, dirty, update, conflict: !busy && !pending && !!conflict, locked, busy,
    editable: !busy && !pending, loading: query.isPending, needsCheck: !!pending || query.isError,
    error, message, review, cancelReview: () => setReview(undefined), submit, clearAvatar,
    refresh: () => void run('check', signal => check(signal, pending)),
    discard: () => reset(), keep: () => current && draft && reset(keepEdits(draft, current)),
  }
}
