import { useInfiniteQuery } from '@tanstack/react-query'
import { useIsFocused } from 'expo-router'
import { useEffect, useMemo, useState } from 'react'
import { getSecurityEvents, markSecurityRead } from '../../api/security'
import { useChatPane, useChats } from '../chatContext'
import { useReadPosition } from '../thread/useReadPosition'
import { eventsFor, SecurityReadCursor } from './events'

const alertKey = (sessionId: string) => ['security', sessionId, 'alerts'] as const

function usePages(important: boolean) {
  const { session: { session_id: sessionId } } = useChats()
  return useInfiniteQuery({
    queryKey: important ? alertKey(sessionId) : ['security', sessionId, 'journal'] as const,
    initialPageParam: undefined as number | undefined,
    queryFn: ({ pageParam, signal }) => getSecurityEvents(sessionId, important, pageParam, signal),
    getNextPageParam: page => page.next_before ?? undefined,
    retry: false, gcTime: 0, staleTime: 10_000, networkMode: 'always',
  })
}

export function useEvents(important: boolean) {
  const query = usePages(important)
  const rows = useMemo(() => eventsFor(query.data?.pages ?? [], important), [query.data, important])
  const first = query.data?.pages[0]
  return { ...query, rows, unread: first?.unread_count ?? 0, lastRead: first?.last_read_id ?? 0 }
}

export function useSecurityPreview() {
  const { system } = useChatPane()
  return { latest: system?.last_event, unreadCount: system?.unread_count ?? 0 }
}

export function useSecurityReads({ lastRead, dataUpdatedAt }: ReturnType<typeof useEvents>) {
  const { session: { session_id: sessionId }, securitySelected, dialog, menu, reloadChats } = useChats()
  const focused = useIsFocused()
  const [cursor] = useState(() => new SecurityReadCursor())
  const read = useReadPosition(focused && securitySelected && !dialog && !menu, seq => {
    void cursor.observe(Number(seq), lastRead, id => markSecurityRead(sessionId, id))
      .then(saved => {
        if (saved) reloadChats()
      })
      .catch(() => { /* Re-measure on the next successful sync. */ })
  })
  const schedule = read.schedule
  useEffect(() => { schedule() }, [dataUpdatedAt, schedule])
  return read
}
