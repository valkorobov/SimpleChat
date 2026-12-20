// Fabric measures within the presented root. Keyboard frames use screen coordinates.
// An iPhone sheet is anchored to the bottom, including at a partial detent.
export function formScrollDelta(
  windowHeight: number, sheetHeight: number | undefined, keyboardY: number,
  visibleTop: number, fieldTop: number, contentBottom: number,
) {
  const origin = sheetHeight ? Math.max(0, windowHeight - sheetHeight) : 0
  const overflow = origin + contentBottom - keyboardY
  // Prefer the field if it and the entire action cannot fit simultaneously.
  return Math.min(fieldTop - visibleTop, Math.max(0, overflow))
}
