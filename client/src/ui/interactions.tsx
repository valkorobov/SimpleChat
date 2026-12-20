import type { ContextActionsProps } from './platformTypes'

// Web and iPad retain their keyboard- and accessibility-invokable action lists.
export const nativeActions = false
export function ContextActions(_props: ContextActionsProps) { return null }
