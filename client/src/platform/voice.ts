import { requireOptionalNativeModule } from 'expo'
import type { CallStatus, VoipRegistration } from '../features/calls/model'

export type NativeVoice = {
  clear(sessionId: string | null): void
  bind(origin: string, sessionId: string): Promise<void>
  enable(): Promise<boolean>
  disable(): Promise<void>
  enabled(): boolean
  registration(): VoipRegistration | null
  endpointId(): string | null
  snapshot(): (CallStatus & { sessionId: string; callId: string; quiet: boolean }) | null
  start(callId: string, title: string): Promise<void>
  incoming(callId: string, title: string, quiet: boolean): Promise<void>
  answer(): void
  end(): void
  mute(muted: boolean): void
  speaker(enabled: boolean): void
  error(): string | null
  addListener(event: 'change', onChange: () => void): { remove(): void }
}

export const voice = requireOptionalNativeModule<NativeVoice>('SimpleChatCalls')
