import type { StyleProp, ViewStyle } from 'react-native'

export type MediaParticipant = {
  identity: string
  local: boolean
  speaking: boolean
  mic: boolean
  camera: boolean
  sharing: boolean
  watching: boolean
  quality: 'unknown' | 'poor' | 'good' | 'excellent' | 'lost'
}

export type RoomMediaOptions = {
  url: string
  token: string
  mic: boolean
  camera: boolean
  binding?: string
  startedAt?: number
  onDisconnect?: () => void
}

export type MediaState = {
  state: 'idle' | 'connecting' | 'connected' | 'reconnecting' | 'failed'
  error: string | null
  participants: MediaParticipant[]
  mic: boolean
  camera: boolean
  sharing: boolean
  screenStop?: number
  canShare: boolean
  canPiP: boolean
  audioBlocked: boolean
}

export type MediaCommands = {
  setMic(on: boolean): Promise<void>
  setCamera(on: boolean): Promise<void>
  switchCamera(): Promise<void>
  setSharing(on: boolean, viewers?: string[]): Promise<void>
  updateViewers(viewers: string[]): Promise<void>
  acceptScreen(identity: string, on: boolean): Promise<void>
  enterPiP(identity: string): Promise<void>
  playAudio(): Promise<void>
}

export type RoomMedia = MediaState & MediaCommands
export type VideoProps = { identity: string; screen?: boolean; style?: StyleProp<ViewStyle> }
export type PreviewProps = { style?: StyleProp<ViewStyle>; onError?: (error: string) => void }
export type Engine = MediaCommands & { close(): void; queue?(count: number): void }
export type Publish = (state: Partial<MediaState>) => void

export const idleMedia: MediaState = {
  state: 'idle', error: null, participants: [], mic: false, camera: false, sharing: false,
  canShare: false, canPiP: false, audioBlocked: false,
}

export const cameraUnavailable = 'Не удалось включить камеру. Проверьте разрешение и выбранное устройство.'
export const micUnavailable = 'Не удалось включить микрофон. Проверьте разрешение и выбранное устройство.'
export const screenUnavailable = 'Не удалось показать экран. Проверьте согласие зрителей и разрешения.'
export const mediaUnavailable = 'Соединение со звонком прервано.'
