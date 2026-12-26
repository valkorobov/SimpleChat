export const replyThreshold = 64

// Keep the left screen edge for stack navigation. A canceled gesture stays
// canceled even if the user's finger changes direction later in the scroll.
export function replySwipe(startX: number, dx: number, dy: number) {
  if (startX < 24) return 'cancel'
  if (Math.max(Math.abs(dx), Math.abs(dy)) < 10) return 'pending'
  if (dx >= 0 || -dx < Math.abs(dy) * 1.6) return 'cancel'
  return dx <= -replyThreshold ? 'commit' : 'drag'
}
