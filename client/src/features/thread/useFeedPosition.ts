import { useCallback, useContext, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { AppState, Keyboard, Platform, type FlatList, type NativeScrollEvent,
  type NativeSyntheticEvent, type ViewInstance } from 'react-native'
import { anchoredOffset, firstVisible, initialPlacement, type Anchor } from './geometry'
import { rowKey, type Row } from './timeline'
import type { useReadPosition } from './useReadPosition'
import { MediaOwner } from '../offline/MediaOwner'
import { drafts } from '../../storage/drafts'
import { SAVE_DELAY } from '../../sync/drafts'

type Options = {
  membershipId: string
  positions: Map<string, Anchor>
  rows: Row[]
  read: Pick<ReturnType<typeof useReadPosition>, 'viewport' | 'pause' | 'ready' | 'schedule'>
  loadEarlier?: () => void
  destination?: Anchor & { focusId?: string }
}

type Layout = { width: number; height: number; content: number }
function sameLayout(previous: Layout, size: { width: number; height: number }, content: number) {
  return Math.abs(previous.width - size.width) <= 1 && Math.abs(previous.height - size.height) <= 1 &&
    Math.abs(previous.content - content) <= 1
}

export function useFeedPosition({ membershipId, positions, rows, read, loadEarlier, destination }: Options) {
  const { viewport, pause, ready, schedule } = read
  const list = useRef<FlatList<Row>>(null)
  const divider = useRef<ViewInstance>(null)
  const cells = useRef(new Map<string, ViewInstance>())
  const waiting = useRef<{ id: string; resume: () => void } | undefined>(undefined)
  const pinned = useRef(!positions.has(membershipId))
  const restoring = useRef(Platform.OS === 'ios' && !pinned.current)
  const [away, setAway] = useState(!pinned.current)
  const scroll = useRef({ y: 0, width: 0, height: 0, content: 0, frame: 0 })
  const followKeyboard = useRef(false)
  const restoreFocus = useRef<string | undefined>(undefined)
  const owner = useContext(MediaOwner)?.owner
  const storage = useMemo(() => {
    if (!owner) return
    let timer: ReturnType<typeof setTimeout> | undefined
    let pending: { rows: Row[]; anchor?: Anchor } | undefined
    const flush = () => {
      clearTimeout(timer)
      if (!pending) return
      const { rows, anchor } = pending
      pending = undefined
      // Run the membership check once after scrolling ends. Never persist an
      // outbox command ID, even when it is the first visible row.
      const row = rows.find(row => 'message_id' in row && (!anchor || row.message_id === anchor.id))
      if (row && 'message_id' in row) {
        void drafts.move(owner, { chat_id: row.chat_id, membership_id: membershipId }, anchor)
      }
    }
    return {
      flush,
      remember(rows: Row[], anchor?: Anchor) {
        pending = { rows, anchor }
        clearTimeout(timer)
        timer = setTimeout(flush, SAVE_DELAY)
      },
    }
  }, [owner, membershipId])

  useLayoutEffect(() => {
    if (!storage) return
    const sub = AppState.addEventListener('change', state => { if (state !== 'active') storage.flush() })
    return () => { sub.remove(); storage.flush() }
  }, [storage])

  const attach = useCallback((key: string, node: ViewInstance | null) => {
    if (!node) { cells.current.delete(key); return }
    cells.current.set(key, node)
    if (waiting.current?.id === key) waiting.current.resume()
  }, [])

  const capture = useCallback((id: string): Anchor => {
    const area = viewport.current?.getBoundingClientRect()
    const cell = cells.current.get(id)?.getBoundingClientRect()
    return { id, offset: area && cell ? cell.top - area.top : 0 }
  }, [viewport])

  // A five-minute transcript can be several screens tall. At the end of
  // the feed keep its beginning visible when expanding, not the last line.
  const anchorExpansion = useCallback((id: string) => {
    if (pinned.current && cells.current.has(id)) positions.set(membershipId, capture(id))
  }, [capture, positions, membershipId])

  const remember = useCallback((nearEnd: boolean) => {
    const current = positions.get(membershipId)
    if (nearEnd) positions.delete(membershipId)
    else if (viewport.current) {
      const area = viewport.current.getBoundingClientRect()
      const cell = current && cells.current.get(current.id)?.getBoundingClientRect()
      // Most scroll events still intersect the same row. Only scan mounted cells
      // when the first row changes, never the entire message history.
      const anchor = current && cell && cell.top <= area.top && cell.bottom > area.top
        ? { id: current.id, offset: cell.top - area.top }
        : firstVisible(area, cells.current)
      if (anchor) positions.set(membershipId, anchor)
    }
    const next = positions.get(membershipId)
    if (next?.id !== current?.id || next?.offset !== current?.offset) storage?.remember(rows, next)
    if (nearEnd === pinned.current) return
    pinned.current = nearEnd
    setAway(!nearEnd)
  }, [positions, membershipId, viewport, storage, rows])

  const align = useCallback(function align() {
    const state = scroll.current
    if (state.frame || !list.current) return
    pause()
    // Native layout and browser scroll anchoring may have already compensated
    // for a prepend. Apply only the remaining difference in screen coordinates.
    function place(attempt = 0, previous?: number) {
      state.frame = 0
      const node = list.current?.getNativeScrollRef()
      const area = viewport.current?.getBoundingClientRect()
      if (!node?.scrollHeight || !area?.height || !list.current) return
      waiting.current = undefined
      const anchor = positions.get(membershipId)
      if (!anchor) restoring.current = false
      const end = Math.max(0, node.scrollHeight - area.height)
      let y = node.scrollTop
      // On Web a resize notification can arrive after the browser has already
      // placed the list and the reader has scrolled up. Respect that newer position.
      if (Platform.OS === 'web' && !anchor && y < state.y - 1 && end - y >= 48 &&
          sameLayout(state, area, node.scrollHeight)) {
        state.y = y
        remember(false)
        ready()
        return
      }
      let offset = end
      if (anchor) {
        const cell = cells.current.get(anchor.id)?.getBoundingClientRect()
        if (cell?.height) {
          offset = Math.min(end, anchoredOffset(y, anchor, cell, area))
        } else {
          // A cached history may take multiple batches to render. Scroll
          // towards the target, but keep the saved offset and reads paused
          // until the cell mounts or the next content size change retries.
          const index = rows.findIndex(row => rowKey(row) === anchor.id)
          if (index >= 0) {
            waiting.current = { id: anchor.id, resume: align }
            list.current.scrollToIndex({ index, animated: false })
            return
          }
          restoring.current = false
        }
      }
      const initial = restoring.current && !!anchor
      if (initial) {
        const placement = initialPlacement(y, offset, end, previous)
        if (placement === 'move' || placement === 'verify') {
          if (placement === 'move') list.current.scrollToOffset({ offset, animated: false })
          // A slow native transition can outlast the usual four attempts.
          // If it stalls, keep the target intact for the next layout/scroll
          // callback or user gesture. Never sample the first unplaced row.
          if (attempt < 30) {
            const measured = placement === 'verify' ? offset : undefined
            state.frame = requestAnimationFrame(() => place(attempt + 1, measured))
          }
          return
        }
        restoring.current = false
        // A short transcript or the final unread message can clamp the
        // requested position to the end of the list.
        if (placement === 'pinned') remember(true)
      }
      if (Math.abs(offset - y) > 1 && attempt < 4) {
        list.current.scrollToOffset({ offset, animated: false })
        // Record a synchronous browser scroll before another layout callback.
        if (Platform.OS !== 'web' || Math.abs(node.scrollTop - offset) > 1) {
          state.frame = requestAnimationFrame(() => place(attempt + 1))
          return
        }
        y = node.scrollTop
      }
      state.y = y
      state.width = area.width
      state.height = area.height
      state.content = node.scrollHeight
      if (!initial) remember(!anchor || end - y <= 1)
      // The source button may have been unmounted by the virtualized list.
      if (Platform.OS === 'web' && restoreFocus.current && document.activeElement === document.body) {
        document.getElementById(restoreFocus.current)?.focus({ preventScroll: true })
      }
      restoreFocus.current = undefined
      ready()
    }
    state.frame = requestAnimationFrame(() => place())
  }, [viewport, membershipId, positions, rows, remember, ready, pause])

  // Apply a jump once, then let normal scroll anchoring take over. In particular,
  // a rerender caused by a receipt must not repeat a previous jump.
  useLayoutEffect(() => {
    if (!destination) return
    restoring.current = false
    restoreFocus.current = destination.focusId
    positions.set(membershipId, { id: destination.id, offset: destination.offset })
  }, [destination, membershipId, positions])

  useLayoutEffect(() => {
    const state = scroll.current
    align()
    return () => {
      waiting.current = undefined
      cancelAnimationFrame(state.frame)
      state.frame = 0
    }
  }, [align, destination])

  useLayoutEffect(() => {
    if (Platform.OS !== 'ios') return
    const will = Keyboard.addListener('keyboardWillShow', () => { followKeyboard.current = pinned.current })
    const did = Keyboard.addListener('keyboardDidShow', () => {
      followKeyboard.current = false
      align()
    })
    const hide = Keyboard.addListener('keyboardWillHide', () => { followKeyboard.current = false })
    const hidden = Keyboard.addListener('keyboardDidHide', align)
    return () => { will.remove(); did.remove(); hide.remove(); hidden.remove() }
  }, [align])

  function beginDrag() {
    followKeyboard.current = false
    restoreFocus.current = undefined
    const state = scroll.current
    if (state.frame || waiting.current || restoring.current) {
      restoring.current = false
      waiting.current = undefined
      cancelAnimationFrame(state.frame)
      state.frame = 0
      ready()
    }
  }

  function onScroll({ nativeEvent }: NativeSyntheticEvent<NativeScrollEvent>) {
    const { contentOffset, contentSize, layoutMeasurement } = nativeEvent
    const y = Math.max(0, contentOffset.y)
    const state = scroll.current
    const previous = state.y
    schedule()
    if (state.frame || waiting.current || followKeyboard.current) return
    if (restoring.current || !sameLayout(state, layoutMeasurement, contentSize.height)) {
      align()
      return
    }
    state.y = y
    const nearEnd = contentSize.height - y - layoutMeasurement.height < 48
    remember(nearEnd)
    if (!nearEnd && y < previous && y < 96) loadEarlier?.()
  }

  function latest() {
    restoring.current = false
    remember(true)
    align()
  }

  function seek(index: number) {
    beginDrag()
    // Loading the last page also removes the control above the list. Keep the
    // divider visible through that resize, then resume normal message anchoring.
    const id = rowKey(rows[index])
    const cell = cells.current.get(id)?.getBoundingClientRect()
    const marker = divider.current?.getBoundingClientRect()
    positions.set(membershipId, { id, offset: cell && marker ? cell.top - marker.top : 0 })
    align()
  }

  return { list, divider, pinned, away, attach, capture, anchorExpansion, align, latest, seek, beginDrag, onScroll }
}
