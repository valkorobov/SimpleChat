type Point = { x: number; y: number }
type Size = { width: number; height: number }
type Rect = Size & { left: number; top: number }

const clamp = (value: number, min: number, max: number) => Math.max(min, Math.min(value, max))

// Coordinates are CSS pixels, including the visual viewport's offset on zoom.
// Prefer the side of the trigger with space. A short window can require overlap.
export function menuPlacement(view: Rect, menu: Size, trigger: Rect, point?: Point) {
  const left = view.left + 8
  const top = view.top + 8
  const right = view.left + view.width - 8
  const bottom = view.top + view.height - 8
  const x = trigger.left + (point ? clamp(point.x, 0, trigger.width) : 0)
  const y = trigger.top + (point ? clamp(point.y, 0, trigger.height) : 0)
  const before = y - 4 - menu.height
  const after = y + 4 + (point ? 0 : trigger.height)
  const alignEnd = x - menu.width + (point ? 0 : trigger.width)
  const above = after + menu.height > bottom && (before >= top || y - top > bottom - after)
  return {
    left: clamp(x + menu.width <= right ? x : alignEnd, left, right - menu.width),
    top: clamp(above ? before : after, top, bottom - menu.height),
  }
}
