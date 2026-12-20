// Use the width of the scene inside its horizontal safe areas. Keeping room for
// both a full row and an iPhone-sized conversation matters more than orientation.
export function sidebarWidth(platform: 'web' | 'ipad' | 'phone', width: number, compact: boolean, fontScale: number) {
  if (platform === 'web') return width < 840 ? 0 : Math.min(380, Math.max(300, width * .32))
  if (platform !== 'ipad' || compact || width < 760) return 0
  const preferred = Math.max(320, Math.round(width * .32), Math.round(300 * fontScale))
  return Math.min(preferred, 400, Math.floor(width - 440))
}
