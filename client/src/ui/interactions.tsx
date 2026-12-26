import type { ContextActionsProps } from './platformTypes'

// Web retains its keyboard- and accessibility-invokable action lists.
export const nativeActions = false
export function getCopyText() {
  const clipboard = typeof navigator === 'undefined' ? undefined : navigator.clipboard
  return clipboard?.writeText?.bind(clipboard)
}
export function ContextActions(_props: ContextActionsProps) { return null }
