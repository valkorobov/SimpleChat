import { requireOptionalNativeModule } from 'expo'

export type PreviewState =
  | { supported: false; enabled: false }
  | { supported: true; enabled: false }
  | { supported: true; enabled: true; publicKey: string }

type PreviewModule = {
  activate(accountId: string, sessionId: string, server: string): PreviewState
  setEnabled(sessionId: string, enabled: boolean): PreviewState
  clear(sessionId: string | null): void
}

export const pushPreviews = requireOptionalNativeModule<PreviewModule>('SimpleChatPushPreviews')
