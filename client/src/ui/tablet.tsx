import { View } from 'react-native'
import type { ChatWindowProps, ComposerFieldProps } from './platformTypes'

export function useKeyboardInset(): number | undefined { return undefined }

export function ChatWindow({ children }: ChatWindowProps) { return children }

export function ComposerField({ children }: ComposerFieldProps) {
  return <View>{children}</View>
}
