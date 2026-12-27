// Build-time switches for staged rollout. They do not grant capabilities:
// the server and both endpoints still have to negotiate media v2.
export const features = {
  mini: typeof process === 'undefined' || process.env.EXPO_PUBLIC_CALL_MINI !== '0',
  pip: typeof process === 'undefined' || process.env.EXPO_PUBLIC_CALL_PIP !== '0',
  share: typeof process === 'undefined' || process.env.EXPO_PUBLIC_CALL_SHARE !== '0',
  blur: typeof process === 'undefined' || process.env.EXPO_PUBLIC_CALL_BLUR !== '0',
}
