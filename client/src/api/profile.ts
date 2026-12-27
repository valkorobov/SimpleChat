import { queryOptions, type QueryClient } from '@tanstack/react-query'
import type { components } from './generated/schema'
import { api, ApiError } from './transport'

type Schema = components['schemas']
export type PublicProfile = Schema['PublicProfile']
export type OwnProfile = Schema['OwnProfile']
export type ProfileUpdate = Schema['ProfileUpdate']

export function removeAvatar(sessionId: string, signal: AbortSignal) {
  return api.request<void>('/me/avatar', { method: 'DELETE', sessionId, activity: true, signal })
}

export async function publicProfile(sessionId: string, id: string, signal?: AbortSignal): Promise<PublicProfile> {
  const profile = await api.request<PublicProfile>('/profiles/' + encodeURIComponent(id), { sessionId, signal })
  if (profile?.account_id !== id) throw new ApiError(502, 'invalid_profile')
  return profile
}

export const profileKey = (sessionId: string) => ['own-profile', sessionId] as const

async function fetchProfile(sessionId: string, signal: AbortSignal) {
  try {
    const profile = await api.request<OwnProfile>('/me/profile', { sessionId, signal })
    if (!api.applyProfile(sessionId, profile)) throw new ApiError(409, 'stale_profile')
    return profile
  } catch (error) {
    if (error instanceof ApiError && (error.status === 404 || error.status === 405)) return null
    throw error
  }
}

// Personal queries are scoped to one authenticated session and never persisted.
// Passive refreshes must not count as interaction or queue writes while offline.
export function profileQuery(sessionId: string) {
  return queryOptions({
    queryKey: profileKey(sessionId), retry: false, networkMode: 'always',
    queryFn: ({ signal }) => fetchProfile(sessionId, signal),
  })
}

// Neither a pre-mutation GET nor cached data returned after cancellation can
// establish whether a lost write succeeded.
export async function checkProfile(client: QueryClient, sessionId: string) {
  const query = profileQuery(sessionId)
  await client.cancelQueries({ queryKey: query.queryKey })
  let request: AbortSignal | undefined
  const result = await client.fetchQuery({
    ...query, queryFn: ({ signal }) => {
      request = signal
      return fetchProfile(sessionId, signal)
    },
  })
  if (!request || request.aborted) throw new ApiError(0, 'cancelled')
  return result
}

export async function saveProfile(client: QueryClient, sessionId: string, body: ProfileUpdate, signal: AbortSignal) {
  const queryKey = profileKey(sessionId)
  try {
    const profile = await api.request<OwnProfile>('/me/profile', { method: 'PATCH', activity: true, sessionId, signal, body })
    await client.cancelQueries({ queryKey })
    if (signal.aborted) throw new ApiError(0, 'cancelled')
    if (!api.applyProfile(sessionId, profile)) throw new ApiError(409, 'stale_profile')
    client.setQueryData(queryKey, profile)
    return profile
  } catch (error) {
    if (error instanceof ApiError && error.status === 409) {
      await client.cancelQueries({ queryKey })
      if (signal.aborted) throw new ApiError(0, 'cancelled')
      const deadline = error.usernameChangeAvailableAt
      if (error.profile && api.applyProfile(sessionId, error.profile)) {
        client.setQueryData(queryKey, error.profile)
      } else if (deadline) {
        client.setQueryData<OwnProfile | null>(queryKey, current => current && current.profile_version === body.expected_version
          ? { ...current, username_change_available_at: deadline } : current)
      }
    }
    throw error
  }
}
