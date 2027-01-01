// Metro resolves .ios.ts and .web.ts on supported platforms.
export function supportsLocal(_duration: number): boolean { return false }

export async function recognizeLocal(_audio: ArrayBuffer, _duration: number, _signal: AbortSignal): Promise<string> {
  throw Error('Local transcription unavailable')
}
