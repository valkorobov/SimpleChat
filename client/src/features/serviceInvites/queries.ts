import { useInfiniteQuery, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { serviceInvites, type InviteRead, type InviteWrite } from '../../api/serviceInvites'
import { ApiError } from '../../api/transport'
import { expiryDelay } from '../../sync/serviceInvites'
import { useChats } from '../chatContext'
import { inviteError } from './strings'

const root = (id: string) => ['service-invites', id] as const
const accessKey = (id: string) => [...root(id), 'access'] as const
const options = { retry: false, gcTime: 0, networkMode: 'always' } as const

function refresh(client: QueryClient, id: string) {
  // A read already in flight can predate the write, even on the first load.
  const queryKey = root(id)
  void client.cancelQueries({ queryKey })
  void client.invalidateQueries({ queryKey })
}

export function useInviteAccess() {
  const { online, session: { session_id: id } } = useChats()
  const client = useQueryClient()
  const query = useQuery({
    ...options, queryKey: accessKey(id), enabled: online,
    queryFn: ({ signal }) => serviceInvites(id).access(signal),
  })
  const access = query.data
  const expiry = access?.next_expiry
  useEffect(() => {
    // On reconnection, wait for a fresh permission check before reopening
    // the form. A grant may have been withdrawn while the device was offline.
    if (!online) void client.resetQueries({ queryKey: accessKey(id) })
  }, [client, id, online])
  useEffect(() => {
    if (!online || !expiry) return
    const handle = setTimeout(() => refresh(client, id), expiryDelay(expiry, Date.now()))
    return () => clearTimeout(handle)
  }, [client, id, expiry, online, query.dataUpdatedAt])
  const allowed = online && !query.isError && !!access && access.role !== 'none'
  return { ...query, allowed, online }
}

export function useInvitePages<T>(key: readonly unknown[], read: InviteRead<{ items: T[]; next_cursor: string | null }>) {
  const { session: { session_id: id } } = useChats()
  const client = useQueryClient()
  const query = useInfiniteQuery({
    ...options, queryKey: [...root(id), 'list', ...key],
    initialPageParam: undefined as string | undefined,
    queryFn: ({ signal, pageParam }) => read(signal, pageParam),
    getNextPageParam: page => page.next_cursor ?? undefined,
  })
  useEffect(() => {
    if (query.error instanceof ApiError && query.error.status === 403) {
      void client.cancelQueries({ queryKey: accessKey(id) })
      client.setQueryData(accessKey(id), null)
    }
  }, [client, id, query.error])
  return { ...query, items: query.data?.pages.flatMap(page => page.items) ?? [] }
}

// A write never enters the mutation cache or an offline queue. In particular,
// the returned code is handed straight to the mounted form that requested it.
export function useInviteCommand() {
  const { session: { session_id: id } } = useChats()
  const client = useQueryClient()
  const running = useRef<AbortController | null>(null)
  const [busy, setBusy] = useState(false)
  const [message, notify] = useState('')
  const [error, fail] = useState('')
  useEffect(() => () => running.current?.abort(), [id])

  async function run<T>(write: InviteWrite<T>, done?: (result: T) => void, failed?: (error: unknown) => void) {
    if (running.current) return
    const controller = new AbortController()
    running.current = controller
    setBusy(true)
    fail('')
    notify('')
    try {
      const result = await write(controller.signal)
      if (!controller.signal.aborted) done?.(result)
    } catch (reason) {
      if (!controller.signal.aborted) {
        fail(inviteError(reason))
        failed?.(reason)
      }
    } finally {
      running.current = null
      if (!controller.signal.aborted) setBusy(false)
      refresh(client, id)
    }
  }

  return { busy, run, message, error, notify, clear() { notify(''); fail('') } }
}
