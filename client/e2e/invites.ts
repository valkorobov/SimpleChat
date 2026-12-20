import { execFileSync } from 'node:child_process'

// Issue codes only for tests that actually run. Never echo the CLI response on error.
export function invitePair(first: string, second: string): [string, string] {
  const cli = process.env.SIMPLECHAT_E2E_CLI
  if (cli) {
    try {
      const { codes } = JSON.parse(execFileSync(cli, ['invites'], {
        encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], timeout: 20_000,
      }))
      if (Array.isArray(codes) && codes.length === 2 && codes.every(code => typeof code === 'string' && code)) {
        return [codes[0], codes[1]]
      }
    } catch { /* Do not attach stdout or stderr to a Playwright failure. */ }
    throw new Error('Не удалось получить два тестовых приглашения')
  }
  const a = process.env['SIMPLECHAT_INVITE_' + first]
  const b = process.env['SIMPLECHAT_INVITE_' + second]
  if (!a || !b) throw new Error(`Задайте SIMPLECHAT_INVITE_${first} и SIMPLECHAT_INVITE_${second}`)
  return [a, b]
}
