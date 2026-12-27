import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { Keyboard, Platform, type FlatList, type NativeScrollEvent,
  type NativeSyntheticEvent, type ViewInstance } from 'react-native'
import { anchoredOffset, firstVisible, type Anchor } from './geometry'
import { rowKey, type Row } from './timeline'
import type { useReadPosition } from './useReadPosition'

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
  const [away, setAway] = useState(!pinned.current)
  const scroll = useRef({ y: 0, width: 0, height: 0, content: 0, frame: 0 })
  const followKeyboard = useRef(false)
  const restoreFocus = useRef<string | undefined>(undefined)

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

  const remember = useCallback((nearEnd: boolean) => {
    if (nearEnd) positions.delete(membershipId)
    else if (viewport.current) {
      const area = viewport.current.getBoundingClientRect()
      const current = positions.get(membershipId)
      const cell = current && cells.current.get(current.id)?.getBoundingClientRect()
      // Most scroll events still intersect the same row. Only scan mounted cells
      // when the first row changes, never the entire message history.
      const anchor = current && cell && cell.top <= area.top && cell.bottom > area.top
        ? { id: current.id, offset: cell.top - area.top }
        : firstVisible(area, cells.current)
      if (anchor) positions.set(membershipId, anchor)
    }
    if (nearEnd === pinned.current) return
    pinned.current = nearEnd
    setAway(!nearEnd)
  }, [positions, membershipId, viewport])

  const align = useCallback(function align() {
    const state = scroll.current
    if (state.frame || !list.current) return
    pause()
    // Native layout and browser scroll anchoring may have already compensated
    // for a prepend. Apply only the remaining difference in screen coordinates.
    function place(attempt = 0) {
      state.frame = 0
      const node = list.current?.getNativeScrollRef()
      const area = viewport.current?.getBoundingClientRect()
      if (!node || !area?.height || !list.current) return
      waiting.current = undefined
      const anchor = positions.get(membershipId)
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
        }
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
      remember(!anchor || end - y <= 1)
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
    if (state.frame || waiting.current) {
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
    if (!sameLayout(state, layoutMeasurement, contentSize.height)) {
      align()
      return
    }
    state.y = y
    const nearEnd = contentSize.height - y - layoutMeasurement.height < 48
    remember(nearEnd)
    if (!nearEnd && y < previous && y < 96) loadEarlier?.()
  }

  function latest() {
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

  return { list, divider, pinned, away, attach, capture, align, latest, seek, beginDrag, onScroll }
}
