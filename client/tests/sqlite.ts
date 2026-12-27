import { DatabaseSync } from 'node:sqlite'
import type { Database } from '../src/storage/repository'

// Run the production SQL against real SQLite; the iOS build verifies SQLCipher.
export function sqlite(path = ':memory:') {
  const raw = new DatabaseSync(path)
  const db: Database = {
    execAsync: async sql => raw.exec(sql),
    runAsync: async (sql, ...args) => raw.prepare(sql).run(...args),
    getFirstAsync: async <T>(sql: string, ...args: (string | number)[]) =>
      raw.prepare(sql).get(...args) as T ?? null,
    getAllAsync: async <T>(sql: string, ...args: (string | number)[]) => raw.prepare(sql).all(...args) as T[],
    withTransactionAsync: async job => {
      raw.exec('BEGIN')
      try {
        await job()
        raw.exec('COMMIT')
      } catch (error) {
        raw.exec('ROLLBACK')
        throw error
      }
    },
    closeAsync: async () => raw.close(),
  }
  return db
}
