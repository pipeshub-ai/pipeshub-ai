/**
 * The cut-over's hold before the flip (`cutover --hold-before-flip --run-job ID`): after the final verify the cut waits, frozen, for one
 * line on its input. Only `flip <run job> <generation>` goes on, and the flip then commits only while that run job is still running at
 * that generation, so a caller that lost its run cannot flip. Anything else ends the cut the usual way: MongoDB is unfrozen.
 */
import type { Readable } from 'node:stream';
import { Client, PoolClient } from 'pg';
import type { MigrationRuntime } from './runtime';

/** How long the store row may take to read on a new connection: an unreachable PostgreSQL must not hold a frozen MongoDB for the OS timeout. */
export const STORE_READ_TIMEOUT_MS = 10_000;

/** A held cut that ended on the end of its input, a signal or a lost hold (sysexits EX_TEMPFAIL): MongoDB was unfrozen, start it again. */
export const EX_TEMPFAIL = 75;

/** The longest input line read; a longer one is a protocol error (a flip line is under 50). */
export const MAX_LINE = 4096;

/** Session lock held while a cut is held: `unfreeze` and a second cut refuse while it is taken (key 7_041_201 is the copy lock). */
export const K_DOCS_HOLD = 7_041_202;

/** The run row of the caller, a `platform.jobs` row of this kind with its generation in `progress.gen`. */
export const RUN_KIND = 'store_migration';

export type HoldAbort = {
  kind: 'abort';
  why: string;
  resumable: boolean;
  /** The input broke the protocol (a line past `MAX_LINE`). */
  badInput?: true;
};
export type HoldWord =
  { kind: 'flip'; runJob: string; gen: string } | HoldAbort;

const FLIP = /^flip ([1-9][0-9]{0,18}) ([1-9][0-9]{0,18})$/;

/** What one input line asks for: only an exact `flip <id> <gen>` is a flip. */
export function readWord(line: string): HoldWord {
  const t = line.trim();
  const [, runJob, gen] = FLIP.exec(t) ?? [];
  if (runJob && gen) return { kind: 'flip', runJob, gen };
  return t === 'abort'
    ? { kind: 'abort', why: 'the caller asked to abort', resumable: false }
    : {
        kind: 'abort',
        why: 'the caller sent a line that is not `flip <run job> <generation>`',
        resumable: false,
      };
}

/** The first reason a held cut must end that came from outside (a signal, the hold connection lost): a value to check and a promise to race. */
export class Stop {
  word?: HoldAbort;
  private fire: (w: HoldAbort) => void = () => undefined;
  readonly when = new Promise<HoldAbort>((r) => {
    this.fire = r;
  });

  /** The stop, read afresh (a check of `word` would stay narrowed across the awaits between two checks). */
  now(): HoldAbort | undefined {
    return this.word;
  }

  trip(why: string): void {
    if (this.word) return;
    this.word = { kind: 'abort', why, resumable: true };
    this.fire(this.word);
  }
}

/** A held cut-over ended by the third signal before its step finished: MongoDB's unfreeze was attempted, nothing has flipped. */
export class ForcedStop extends Error {
  constructor() {
    super(
      'a third signal stopped the held cut-over: the unfreeze of MongoDB was attempted and nothing was flipped',
    );
    this.name = 'ForcedStop';
  }
}

/**
 * The third signal's way out: `escape` tries `unfreeze`, then calls `onForced` (the command line ends the process there) or, without
 * it, rejects `forced` with `ForcedStop` for the caller to race against the cut.
 */
export function forcedEscape(
  unfreeze: () => Promise<unknown>,
  onForced?: () => never,
): { escape: () => void; forced: Promise<never> } {
  let fail: (e: ForcedStop) => void = () => undefined;
  const forced = new Promise<never>((_resolve, reject) => {
    fail = reject;
  });
  const escape = (): void => {
    void unfreeze()
      .catch(() => false)
      .finally(() => {
        if (onForced) onForced();
        else fail(new ForcedStop());
      });
  };
  return { escape, forced };
}

/**
 * SIGINT and SIGTERM trip `stop` instead of ending the process, until the returned function takes the trap off. The third signal also
 * calls `escape` once: the way out for an operator who will not wait for the step in progress.
 */
export function trapSignals(stop: Stop, escape?: () => void): () => void {
  let n = 0;
  const on = (s: NodeJS.Signals): void => {
    stop.trip(`the cut was held and got ${s}`);
    n += 1;
    if (n === 3) escape?.();
  };
  process.on('SIGINT', on);
  process.on('SIGTERM', on);
  return () => {
    process.off('SIGINT', on);
    process.off('SIGTERM', on);
  };
}

/** The first newline-ended line of `input` within `ms`. The end of the input (a last line without its newline included) or `stop` is an abort the caller can resume from. */
export function waitForWord(
  input: Readable,
  ms: number,
  stop: Stop = new Stop(),
): Promise<HoldWord> {
  return new Promise((resolve) => {
    let buf = '';
    let over = false;
    const done = (w: HoldWord): void => {
      if (over) return;
      over = true;
      clearTimeout(timer);
      input.off('data', onData);
      input.off('end', onEnd);
      input.off('close', onEnd);
      input.off('error', onEnd);
      input.pause();
      resolve(w);
    };
    const onData = (d: Buffer | string): void => {
      buf += String(d);
      const i = buf.indexOf('\n');
      if ((i < 0 ? buf.length : i) > MAX_LINE)
        done({
          kind: 'abort',
          why: `the caller sent a line longer than ${String(MAX_LINE)} characters`,
          resumable: false,
          badInput: true,
        });
      else if (i >= 0) done(readWord(buf.slice(0, i)));
    };
    const onEnd = (): void => {
      done({
        kind: 'abort',
        why: 'the input ended while the cut was held',
        resumable: true,
      });
    };
    const timer = setTimeout(
      () => {
        done({
          kind: 'abort',
          why: 'the freeze budget was used up while the cut was held',
          resumable: false,
        });
      },
      Math.max(0, ms),
    );
    void stop.when.then(done);
    input.on('data', onData);
    input.once('end', onEnd);
    input.once('close', onEnd);
    input.once('error', onEnd);
    if (input.readableEnded) onEnd();
  });
}

/**
 * `K_DOCS_HOLD` on a connection of its own, or null when another process holds it. Ending the client lets it go. A connection lost while
 * it holds the lock trips `stop`: the lock went with the session.
 */
export async function takeDocsHold(
  rt: MigrationRuntime,
  stop?: Stop,
): Promise<Client | null> {
  const c = new Client({
    connectionString: rt.cfg.pgMigrateUrl,
    application_name: 'docstore-migrate hold',
    keepAlive: true,
    connectionTimeoutMillis: STORE_READ_TIMEOUT_MS,
  });
  c.on('error', (e) => {
    stop?.trip(`the hold lock was lost (${e.message})`);
  });
  await c.connect();
  try {
    // the key PostgreSQL sent at connect names the server session; through a pooler it is the pooler's and the lock would hold nothing
    const pid = (
      await c.query<{ pid: number }>('SELECT pg_backend_pid() AS pid')
    ).rows[0]?.pid;
    if (pid !== (c as Client & { processID?: number | null }).processID)
      throw new Error(
        'PG_MIGRATE_URL must be a direct address to PostgreSQL, not through any connection pooler or proxy: the hold is a session lock',
      );
    const got = (
      await c.query<{ ok: boolean }>(
        '/* pipeshub:migrate.docs_hold */ SELECT pg_try_advisory_lock($1) AS ok',
        [K_DOCS_HOLD],
      )
    ).rows[0]?.ok;
    if (got) {
      c.once('end', () => {
        stop?.trip('the hold lock was lost (its connection ended)');
      });
      return c;
    }
  } catch (e) {
    await c.end().catch(() => undefined);
    throw e;
  }
  await c.end().catch(() => undefined);
  return null;
}

/** Runs `fn` only while no cut is held (the held cut unfreezes by itself); false when one is. */
export async function unlessHeld<T>(
  rt: MigrationRuntime,
  fn: () => Promise<T>,
): Promise<{ held: true } | { held: false; value: T }> {
  const c = await takeDocsHold(rt);
  if (!c) return { held: true };
  try {
    return { held: false, value: await fn() };
  } finally {
    await c.end().catch(() => undefined);
  }
}

/** The flip's update, committed only while run job `runJob` is still running at generation `gen` (the row is locked first). */
export async function flipWhileRunAt(
  c: PoolClient,
  runJob: string,
  gen: string,
  update: () => Promise<{ rowCount: number | null }>,
): Promise<{ rowCount: number | null }> {
  await c.query('BEGIN');
  try {
    const run = await c.query(
      "SELECT 1 FROM platform.jobs WHERE id = $1::bigint AND kind = $2 AND status = 'running' AND (progress ->> 'gen')::bigint = $3::bigint FOR UPDATE",
      [runJob, RUN_KIND, gen],
    );
    if (run.rowCount !== 1)
      throw new Error(
        `run job ${runJob} is not running at generation ${gen}: the flip was refused`,
      );
    const up = await update();
    await c.query('COMMIT');
    return up;
  } catch (e) {
    await c.query('ROLLBACK').catch(() => undefined);
    throw e;
  }
}
