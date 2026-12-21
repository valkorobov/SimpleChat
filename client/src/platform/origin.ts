/** Accept a bare HTTPS origin. Reject paths and credentials before URL can normalize them. */
export function iosOrigin(configured: string | undefined, development = false): string | undefined {
  const value = configured ?? (development ? 'https://localhost:8443' : undefined);
  const match = value?.trim().match(/^https:\/\/([a-z0-9.-]+|\[[a-f0-9:.]+\])(?::(\d{1,5}))?\/?$/i);
  if (!match || Number(match[2]) === 0) return;
  const host = match[1].toLowerCase();
  if (!host.startsWith('[') && (host.length > 253 ||
    host.split('.').some(label => !/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label)))) return;
  try {
    const url = new URL(match[0]);
    // Reject ambiguous IPv4 spellings such as 127.1 and octal addresses.
    if (!host.startsWith('[') && url.hostname !== host) return;
    return url.origin;
  } catch {
    return;
  }
}
