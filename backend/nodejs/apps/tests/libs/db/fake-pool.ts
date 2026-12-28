import { PgClient, PgPool } from '../../../src/libs/db/uow'

export type Result = { rows?: any[]; rowCount?: number; command?: string }
export type Responder = (text: string, values: unknown[] | undefined, n: number) => Result | Promise<Result>

export interface Call { text: string; values?: unknown[]; name?: string }

/** The values that stand in the prologue's text as literals, in the order of its parameters. */
function literalValues(text: string): unknown[] {
  const setting = (name: string) => new RegExp(`set_config\\('${name}', (?:'([^']*)'|NULL), true\\)`).exec(text)?.[1] ?? null
  const fence = /CASE WHEN '(\w+)'::boolean THEN [\w.]+\('(-?\d+)'::int\)/.exec(text)
  return [
    ...['role', 'app.org_id', 'app.request_id', 'app.user_id', 'statement_timeout', 'lock_timeout', 'plan_cache_mode', 'work_mem'].map(setting),
    ...(fence ? [fence[1] === 'true', Number(fence[2])] : []),
  ]
}

/** Scripted stand-in for pg.Pool. The default responder answers the prologue with role 'none'. */
export class FakePool implements PgPool {
  /** The statements; those that came in one message (BEGIN and the prologue, the check and COMMIT) are listed one by one. */
  calls: Call[] = []
  /** The texts as they were sent. */
  messages: string[] = []
  connects = 0
  /** what `getTransactionStatus()` answers */
  status: () => string = () => 'T'
  released: Array<boolean | Error | undefined> = []
  constructor(public responder: Responder = () => ({ rows: [] }), public connectError?: Error) {}

  async connect(): Promise<PgClient> {
    this.connects++
    if (this.connectError) throw this.connectError
    return {
      query: async (q) => {
        this.messages.push(q.text)
        const parts = q.text.split(/;\n(?=BEGIN|WITH pre AS|COMMIT$)/)
        if (parts.length === 1) return this.answer(q)
        const results = []
        for (const text of parts) results.push(await this.answer(/^WITH pre AS/.test(text) ? { text, values: literalValues(text) } : { text }))
        return results as never
      },
      getTransactionStatus: () => this.status(),
      release: (d) => { this.released.push(d) },
    }
  }

  private async answer(q: Call): Promise<{ rows: unknown[]; rowCount: number | null; command?: string }> {
    this.calls.push(q)
    const r = await this.responder(q.text, q.values, this.calls.length)
    if (/^WITH pre AS/.test(q.text)) return { rows: r.rows?.length ? r.rows : [{ r: 'none', fence: null, ts: 'T0' }], rowCount: 1 }
    if (/pipeshub:kernel\.commit_probe/.test(q.text)) {
      if (!q.text.includes(`'${r.rows?.[0]?.ts ?? 'T0'}'`)) throw pgError('22012', 'division by zero')
      return { rows: [{}], rowCount: 1 }
    }
    if (/^(BEGIN|COMMIT|ROLLBACK)/.test(q.text)) return { rows: r.rows ?? [], rowCount: null, command: r.command }
    return { rows: r.rows ?? [], rowCount: r.rowCount ?? (r.rows?.length ?? 0) }
  }

  get userCalls(): Call[] { return this.calls.filter((c) => !/^(BEGIN|COMMIT|ROLLBACK$|WITH pre AS|\/\* pipeshub:kernel\.commit_probe)/.test(c.text)) }
  get prologue(): Call { return this.calls.find((c) => /^WITH pre AS/.test(c.text)) as Call }
}

export function pgError(code: string, message = code): Error {
  return Object.assign(new Error(message), { code })
}
