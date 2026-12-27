// getComputedStyle serializes opaque sRGB colors as rgb(), even for hex inputs.
export function rgb(hex: string) {
  const channels = [1, 3, 5].map(offset => parseInt(hex.slice(offset, offset + 2), 16))
  return `rgb(${channels.join(', ')})`
}
