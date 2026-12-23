/**
 * The cut-over's hold before the flip (`cutover --hold-before-flip --run-job ID`): after the final verify the cut waits, frozen, for one
 * line on its input. Only `flip <run job> <generation>` goes on, and the flip then commits only while that run job is still running at
 * that generation, so a caller that lost its run cannot flip. Anything else ends the cut the usual way: MongoDB is unfrozen.
 */
import { createInterface } from 'node:readline';
import type { Readable } from 'node:stream';
import { Client, PoolClient } from 'pg';
import type { MigrationRuntime } from './runtime';

/** Session lock held while a cut is held: `unfreeze` and a second cut refuse while it is taken (key 7_041_201 is the copy lock). */
export const K_DOCS_HOLD = 7_041_202;

/** The run row of the caller, a `platform.jobs` row of this kind with its generation in `progress.gen`. */
export const RUN_KIND = 'store_migration';

export type HoldWord =
  | { kind: 'flip'; runJob: string; gen: string }
  | { kind: 'abort'; why: string; resumable: boolean };

const FLIP = /^flip ([1-9][0-9]{0,18}) ([1-9][0-9]{0,18})$/;

/** What one input line asks for: only an exact `flip <id> <gen>` is a flip. */
export function readWord(line: string): HoldWord {
  const m = FLIP.exec(line.replace(/\r$/, ''));
  const [, runJob, gen] = m ?? [];
  if (runJob && gen) return { kind: 'flip', runJob, gen };
  return line.trim() === 'abort'
    ? { kind: 'abort', why: 'the caller asked to abort', resumable: false }
    : {
        kind: 'abort',
        why: 'the caller sent a line that is not `flip <run job> <generation>`',
        resumable: false,
      };
}

/** The first line of `input` within `ms`. The end of the input or SIGINT/SIGTERM is an abort the caller can resume from. */
export function waitForWord(input: Readable, ms: number): Promise<HoldWord> {
  return new Promise((resolve) => {
    const rl = createInterface({ input, terminal: false });
    const done = (w: HoldWord): void => {
      clearTimeout(timer);
      process.off('SIGINT', onSignal);
      process.off('SIGTERM', onSignal);
      rl.off('close', onClose);
      rl.close();
      resolve(w);
    };
    const onSignal = (s: NodeJS.Signals): void => {
      done({
        kind: 'abort',
        why: `the cut was held and got ${s}`,
        resumable: true,
      });
    };
    const onClose = (): void => {
      done({
        kind: 'abort',
        why: 'the input ended while the cut was held',
        resumable: true,
      });
    };
    process.once('SIGINT', onSignal);
    process.once('SIGTERM', onSignal);
    rl.once('line', (l) => {
      done(readWord(l));
    });
    rl.once('close', onClose);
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
  });
}

/** `K_DOCS_HOLD` on a connection of its own, or null when another process holds it. Ending the client lets it go. */
export async function takeDocsHold(
  rt: MigrationRuntime,
): Promise<Client | null> {
  const c = new Client({
    connectionString: rt.cfg.pgMigrateUrl,
    application_name: 'docstore-migrate hold',
  });
  await c.connect();
  try {
    const got = (
      await c.query<{ ok: boolean }>(
        '/* pipeshub:migrate.docs_hold */ SELECT pg_try_advisory_lock($1) AS ok',
        [K_DOCS_HOLD],
      )
    ).rows[0]?.ok;
    if (got) return c;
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
      "SELECT 1 FROM platform.jobs WHERE id = $1::bigint AND kind = $2 AND status = 'running' AND progress ->> 'gen' = $3 FOR UPDATE",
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
