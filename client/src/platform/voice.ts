import { requireOptionalNativeModule } from 'expo'
import type { Calls, CallStatus, VoipRegistration } from '../features/calls/model'

export type NativeVoice = Pick<Calls, 'quality' | 'savings' | 'getSavings' | 'diagnostics' | 'share' | 'secure' |
  'blur' | 'getBlur' | 'getCanBlur' | 'pip'> & {
  clear(sessionId: string | null): void
  bind(origin: string, sessionId: string): Promise<void>
  enable(): Promise<boolean>
  disable(): Promise<void>
  enabled(): boolean
  registration(): VoipRegistration | null
  endpointId(): string | null
  snapshot(): (CallStatus & { sessionId: string; callId: string; quiet: boolean }) | null
  prepareVideo(): Promise<boolean>
  start(callId: string, title: string, video: boolean): Promise<void>
  incoming(callId: string, title: string, quiet: boolean, video: boolean): Promise<void>
  answer(video: boolean): void
  camera(enable: boolean): void
  flip(): void
  receive(allow: boolean, request: string): void
  end(): void
  mute(muted: boolean): void
  speaker(enabled: boolean): void
  error(): string | null
  addListener(event: 'change', onChange: () => void): { remove(): void }
}

export const voice = requireOptionalNativeModule<NativeVoice>('SimpleChatCalls')
