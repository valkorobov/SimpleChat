/** Only local development has an implicit API. Never redirect a malformed override. */
export function iosOrigin(configured: string | undefined, development: boolean): string | undefined {
  const value = configured ?? (development ? 'https://localhost:8443' : undefined);
  const origin = value?.trim().replace(/\/$/, '');
  const match = origin?.match(/^https:\/\/[a-zA-Z0-9.-]+(?::(\d{1,5}))?$/);
  if (!match || (match[1] && (Number(match[1]) < 1 || Number(match[1]) > 65535))) return;
  return origin;
}
