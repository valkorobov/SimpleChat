export type Box = { top: number; bottom: number; left: number; right: number }
export type Anchor = { id: string; offset: number }

// On a short, wide iOS window place the tray beside the editor. At 540 pt
// there is room for a two-sticker tray, a 320 pt composer and the margins.
export function inlineInput(width: number, height: number, line: number) {
  const field = Math.max(44, Math.ceil(line + 22))
  // The stacked layout needs a tray, a gap and 26 pt of vertical padding.
  if (width < 540 || height <= 0 || height >= field + 44 + 8 + 26) return
  // Share the remaining space between the footer and panel insets. Keep
  // one line of Dynamic Type visible even above the prediction strip.
  const inset = Math.max(0, Math.min(4, Math.floor((height - Math.max(44, line)) / 4)))
  const maxTray = Math.max(44, height - 2 * inset)
  const row = Math.max(44, Math.min(field, maxTray - 2 * inset))
  const padding = Math.max(0, Math.min(11, Math.floor((row - line) / 2)))
  return { minHeight: row, maxHeight: row, maxTray, inset, padding }
}

// Keep at least a touch target for the field, then a scrollable tray and some
// history. Round down to a whole line when a small window cannot show six.
export function inputLimits(available: number, line: number, tray: number) {
  const padding = 22
  const minHeight = Math.max(44, Math.ceil(line + padding))
  const room = Math.max(0, available - minHeight - 8)
  const reserve = Math.min(56, Math.max(0, room - 44))
  const maxTray = Math.max(44, Math.min(220, room - reserve))
  const budget = available - reserve - (tray ? Math.min(tray, maxTray) + 8 : 0)
  const lines = Math.min(6, Math.floor((budget - padding) / line))
  return { minHeight, maxTray, maxHeight: Math.max(minHeight, Math.ceil(lines * line + padding)) }
}

export function intersect(a: Box, b: Box): Box {
  return { left: Math.max(a.left, b.left), right: Math.min(a.right, b.right),
    top: Math.max(a.top, b.top), bottom: Math.min(a.bottom, b.bottom) }
}

const width = (box: Box) => Math.max(0, box.right - box.left)
const height = (box: Box) => Math.max(0, box.bottom - box.top)
const area = (box: Box) => width(box) * height(box)

// Measure the actual message, without the author, date, time or unread divider.
// For long messages the reference is a viewport full of text.
export function readable(content: Box, viewport: Box, cover?: Box) {
  const visible = intersect(viewport, content)
  const reference = Math.min(width(content), width(viewport)) * Math.min(height(content), height(viewport))
  if (!reference || height(visible) < Math.min(12, height(content) / 2)) return false
  const hidden = cover ? area(intersect(visible, cover)) : 0
  return (area(visible) - hidden) * 2 >= reference
}

// Anchor to the message itself. A date or unread divider above it may disappear on re-entry.
export function firstVisible(view: Box, cells: Map<string, { getBoundingClientRect(): Box }>) {
  let first: Anchor | undefined
  for (const [id, cell] of cells) {
    const rect = cell.getBoundingClientRect()
    if (!area(intersect(view, rect))) continue
    const offset = rect.top - view.top
    if (!first || offset < first.offset) first = { id, offset }
    if (offset <= 0) break
  }
  return first
}

export function anchoredOffset(y: number, anchor: Anchor, row: Box, viewport: Box) {
  // An edit can make the old negative offset taller than the entire message.
  const offset = anchor.offset + height(row) > 0 ? anchor.offset : Math.min(0, 22 - height(row))
  return Math.max(0, y + row.top - viewport.top - offset)
}

// UIKit can report scrollTop=0 for several frames after a non-animated
// scroll, or briefly reach the target before the first layout resets it.
// Verify the same destination in two consecutive native measurements.
export function initialPlacement(y: number, target: number, end: number, previous?: number) {
  if (Math.abs(target - y) > 1) return 'move'
  if (previous === undefined || Math.abs(previous - target) > 1) return 'verify'
  return end - y <= 1 ? 'pinned' : 'settled'
}
