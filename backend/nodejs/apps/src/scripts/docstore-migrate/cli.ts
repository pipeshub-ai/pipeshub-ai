import { Logger } from '../../libs/services/logger.service';
import { recordDocumentsMove } from '../../libs/config/store-record';
import { loadConfig, redact } from './config';
import { Log, bulk, StoppedForTest } from './bulk';
import { cancelDrain, drain } from './drain';
import { readMongoFence } from './fence';
import { follow, followStart } from './follow';
import { MAPPINGS } from './mapping';
import { migrateOffline } from './offline';
import {
  CutoverReport,
  cutover,
  onlineStart,
  onlineVerify,
  unfreeze,
} from './online';
import { EX_TEMPFAIL, unlessHeld } from './hold';
import { preflight } from './preflight';
import { reset } from './reset';
import { MigrationRuntime } from './runtime';
import { postLoad, runMigrateJob } from './schema';
import { JobState, MIGRATION_JOB_KINDS } from './state';
import { verifyAll } from './verify';

export interface Args {
  cmd: string;
  sub?: string;
  flags: Map<string, string | true>;
  /** Flags given more than once and words after the first: refused by `checkFlags` (the last of a repeated flag would win). */
  repeated?: string[];
  extra?: string[];
}

/** What `status` says about the import login: nothing while a migration job runs or the login is shut, else how to shut it. */
export function importLoginWarning(
  open: boolean,
  migrating: boolean,
): string | undefined {
  return open && !migrating
    ? 'the import login (pipeshub_import) can log in and no migration job is running: close it with scripts/migrate-to-postgres.sh --close-login, or ALTER ROLE pipeshub_import NOLOGIN'
    : undefined;
}

export function parse(argv: string[]): Args {
  const [cmd = 'help', ...rest] = argv;
  const flags = new Map<string, string | true>();
  const repeated: string[] = [];
  const extra: string[] = [];
  let sub: string | undefined;
  for (let i = 0; i < rest.length; i++) {
    const a = rest[i] as string;
    if (a.startsWith('--')) {
      const k = a.slice(2);
      if (flags.has(k)) repeated.push(k);
      const next = rest[i + 1];
      if (next !== undefined && !next.startsWith('--')) {
        flags.set(k, next);
        i += 1;
      } else flags.set(k, true);
    } else if (sub === undefined) sub = a;
    else extra.push(a);
  }
  return {
    cmd,
    ...(sub ? { sub } : {}),
    flags,
    ...(repeated.length ? { repeated } : {}),
    ...(extra.length ? { extra } : {}),
  };
}

/** A command line that cannot be run as written: exit 2, before anything is touched. */
export class UsageError extends Error {}

/** The text operand of `--k`: absent is undefined; a flag without a value, or with an empty one, is refused rather than read as "on". */
export function strFlag(a: Args, k: string): string | undefined {
  if (!a.flags.has(k)) return undefined;
  const v = a.flags.get(k);
  if (typeof v !== 'string' || v.trim() === '')
    throw new UsageError(`--${k} needs a value`);
  return v;
}

/** The number operand of `--k`: finite and within the range of the option, or refused. */
export function numFlag(
  a: Args,
  k: string,
  o: { min: number; max?: number; int?: boolean },
): number | undefined {
  const v = strFlag(a, k);
  if (v === undefined) return undefined;
  const n = Number(v);
  if (
    !Number.isFinite(n) ||
    n < o.min ||
    (o.max !== undefined && n > o.max) ||
    (o.int === true && !Number.isInteger(n))
  )
    throw new UsageError(
      `--${k} must be ${o.int === true ? 'a whole number' : 'a number'} from ${String(o.min)}${o.max !== undefined ? ` to ${String(o.max)}` : ''}, not '${v}'`,
    );
  return n;
}

const COMMANDS = new Set([
  'preflight',
  'schema',
  'bulk',
  'follow',
  'post_load',
  'verify',
  'drain',
  'migrate',
  'cutover',
  'unfreeze',
  'reset',
  'finalize',
  'status',
  'reverse',
  'rollback',
]);

/**
 * The flags each command reads. A flag that is not in its command's list is refused: a typo such as `--dryrun` for `--dry-run` would
 * otherwise be ignored and the command would run for real. `--help` is allowed everywhere.
 */
export const FLAGS: Record<string, string[]> = {
  preflight: ['allow-clients'],
  schema: [],
  bulk: ['only', 'stop-after-batches'],
  follow: ['until-idle'],
  post_load: [],
  verify: ['only', 'sample', 'incremental'],
  drain: ['wait', 'force', 'confirm-fence-armed', 'cancel'],
  migrate: [
    'offline',
    'online',
    'dry-run',
    'allow-clients',
    'allow-writers',
    'sample',
  ],
  cutover: [
    'dry-run',
    'drain-wait',
    'force-drain',
    'max-freeze',
    'grace',
    'max-lag',
    'fence-armed',
    'shadow-clean',
    'fail-at',
    'hold-before-flip',
    'run-job',
  ],
  unfreeze: [],
  reset: ['yes', 'force', 'abandon-release'],
  finalize: ['yes'],
  status: [],
  reverse: ['until-idle'],
  rollback: [
    'reverse',
    'online',
    'allow-clients',
    'allow-writers',
    'sample',
    'max-freeze',
    'fail-at',
  ],
};

/** The flags that take a value; every other flag is a switch and takes none (`--force false` would otherwise turn force on). */
export const VALUE_FLAGS = new Set([
  'only',
  'stop-after-batches',
  'until-idle',
  'sample',
  'wait',
  'drain-wait',
  'max-freeze',
  'grace',
  'max-lag',
  'fail-at',
  'run-job',
]);

/** What can be refused from the words alone: a flag the command does not have, a `follow` that is neither `start` nor `run`, and flags that exclude each other. */
export function checkFlags(a: Args): void {
  const allowed = FLAGS[a.cmd] ?? [];
  if (a.repeated?.length)
    throw new UsageError(`--${a.repeated[0]} is given more than once`);
  // only follow takes a word (start or run); any other word is a mistake, not something to ignore
  const words = [...(a.sub !== undefined ? [a.sub] : []), ...(a.extra ?? [])];
  if (words.length > (a.cmd === 'follow' ? 1 : 0))
    throw new UsageError(
      `'${a.cmd}' does not take '${words[words.length - 1]}'`,
    );
  for (const [k, v] of a.flags) {
    if (k !== 'help' && !allowed.includes(k))
      throw new UsageError(
        `--${k} is not a flag of '${a.cmd}'${allowed.length ? ` (it has ${allowed.map((x) => `--${x}`).join(', ')})` : ' (it has none)'}`,
      );
    if (!VALUE_FLAGS.has(k) && v !== true)
      throw new UsageError(`--${k} takes no value (got '${v}')`);
  }
  if (a.cmd === 'follow' && a.sub !== 'start' && a.sub !== 'run')
    throw new UsageError('follow needs `start` or `run`');
  if (a.cmd === 'migrate' && a.flags.has('offline') && a.flags.has('online'))
    throw new UsageError(
      'use `migrate --offline` or `migrate --online`, not both',
    );
  if (a.cmd === 'rollback') {
    if (a.flags.has('online') && a.flags.has('reverse'))
      throw new UsageError(
        '`rollback --online` follows the change log back: --reverse is the full copy of the offline rollback',
      );
    for (const k of ['sample', 'max-freeze'])
      if (a.flags.has(k) && !a.flags.has('online'))
        throw new UsageError(`--${k} is a flag of \`rollback --online\``);
  }
  if (
    a.cmd === 'cutover' &&
    a.flags.has('hold-before-flip') !== a.flags.has('run-job')
  )
    throw new UsageError(
      '--hold-before-flip and --run-job go together: the flip names the run job that holds the cut',
    );
  if (a.cmd === 'verify' && a.flags.has('incremental') && a.flags.has('only'))
    throw new UsageError(
      'an incremental verify has no collection scope: --only does not apply',
    );
}

/** Everything a command reads from its flags, checked before a connection is opened. */
function plan(a: Args): {
  only?: string[];
  stopAfterBatches?: number;
  idleMs: number;
  sample?: number;
  waitMs: number;
  secs: Record<string, number | undefined>;
  failAt?: string;
  runJob?: number;
} {
  const onlyRaw = strFlag(a, 'only');
  const only = onlyRaw
    ?.split(',')
    .map((x) => x.trim())
    .filter((x) => x !== '');
  if (only?.length === 0) throw new UsageError('--only needs collection names');
  // an unknown name would make bulk and verify do nothing and still succeed
  const unknown = only?.filter(
    (x) => !MAPPINGS.some((m) => m.collection === x),
  );
  if (unknown?.length)
    throw new UsageError(
      `--only names no known collection: ${unknown.join(', ')}`,
    );
  const stop = numFlag(a, 'stop-after-batches', { min: 1, int: true });
  const idle = numFlag(a, 'until-idle', { min: 0 });
  const sample = numFlag(a, 'sample', { min: 0.000001, max: 1 });
  const wait = numFlag(a, 'wait', { min: 0 });
  const secs: Record<string, number | undefined> = {};
  // past 2^31-1 ms a Node timer fires at once, so a longer wait or budget would be none
  for (const k of ['drain-wait', 'max-freeze', 'grace', 'max-lag'])
    secs[k] = numFlag(a, k, { min: 0, max: 2_147_483 });
  const failAt = strFlag(a, 'fail-at');
  const runJob = numFlag(a, 'run-job', { min: 1, int: true });
  return {
    ...(only ? { only } : {}),
    ...(stop !== undefined ? { stopAfterBatches: stop } : {}),
    idleMs: (idle ?? 0) * 1000,
    ...(sample !== undefined ? { sample } : {}),
    waitMs: (wait ?? 300) * 1000,
    secs,
    ...(failAt !== undefined ? { failAt } : {}),
    ...(runJob !== undefined ? { runJob } : {}),
  };
}

const out = (o: unknown): void =>
  void process.stdout.write(`${JSON.stringify(o, null, 2)}\n`);
const log: Log = (event, data) =>
  void process.stderr.write(
    `${JSON.stringify({ at: new Date().toISOString(), event, ...data })}\n`,
  );

export const HELP = `commands: preflight, schema, bulk, follow, post_load, verify, drain, migrate --offline, migrate --online, cutover, unfreeze, reverse, rollback [--reverse|--online], reset, finalize, status
--yes (finalize): end the bridge window of a finished move to PostgreSQL: the key map is removed and an online rollback is no longer
  offered (stop the reverse follower first).
--confirm-fence-armed (drain): every application process runs with DOC_STORE_FENCE=on. Without it drain refuses while a connected
  application client does not name its connections pipeshub-fenced, because a process that does not wrap its writes keeps writing
  whatever the fence says.
--abandon-release (reset): reset although a rollback has not finished letting go of what the move held in PostgreSQL (run rollback
  again instead). The carriers given up are recorded in the cancelled job.
--hold-before-flip --run-job ID (cutover): after the final verify, wait frozen for one line on standard input. Only
  \`flip ID GEN\` goes on, and the flip commits only while run job ID is running at generation GEN; any other line, the end of the input,
  SIGINT, SIGTERM or the freeze budget unfreezes MongoDB (exit 75 for the end of the input, a signal or a lost hold connection).
  A line counts only once its newline is read; a line over 4096 characters is a protocol error (MongoDB unfrozen, exit 2).
  From the freeze until the flip begins, SIGINT or SIGTERM ends the cut at its next step; the third one unfreezes MongoDB at once
  and exits 75 without a report; once the flip has begun, signals are ignored and the cut finishes.
  PG_MIGRATE_URL must reach PostgreSQL directly, not through any connection pooler or proxy.
  A process killed outright (SIGKILL) while held leaves MongoDB read-only until its caller thaws it or \`unfreeze\` runs
  (which needs PG_MIGRATE_URL and refuses while a cut is held).
--allow-clients (migrate --offline, preflight): go on although an application is still connected to MongoDB. WRITES THAT APPLICATION
  MAKES AFTER THE COPY BEGINS CAN BE LOST (they are fenced off or land after the copy read the data). Stop the application instead.`;

/** A cut-over's exit: 0 flipped, 75 a held cut to start again (MongoDB unfrozen), 2 a protocol error on the hold's input, 1 otherwise. */
export const cutoverExit = (r: CutoverReport): number =>
  r.ok ? 0 : r.resumable ? EX_TEMPFAIL : r.badInput ? 2 : 1;

/** Exit codes: 0 done, 1 findings (red preflight, diffs, refused), 2 error, 75 a held cut-over to start again. */
export async function runCli(
  argv: string[],
  env: NodeJS.ProcessEnv,
): Promise<number> {
  Logger.consoleToStderr();
  const a = parse(argv);
  if (a.cmd === 'help' || a.cmd === '--help' || a.flags.has('help')) {
    process.stdout.write(`${HELP}\n`);
    return 0;
  }
  // what can be refused without a server is refused first: no configuration is read and no connection is opened
  if (!COMMANDS.has(a.cmd)) {
    process.stderr.write(`${redact(HELP)}\n`);
    return 2;
  }
  if (a.cmd === 'finalize' && !a.flags.has('yes')) {
    process.stderr.write(
      'finalize removes the key map and ends the online rollback; pass --yes\n',
    );
    return 2;
  }
  if (a.cmd === 'reset' && !a.flags.has('yes')) {
    process.stderr.write(
      'reset deletes every copied row in PostgreSQL; pass --yes\n',
    );
    return 2;
  }
  if (
    a.cmd === 'migrate' &&
    !a.flags.has('online') &&
    !a.flags.has('offline')
  ) {
    process.stderr.write(
      'use `migrate --offline` (the application is stopped) or `migrate --online` (it keeps running)\n',
    );
    return 2;
  }
  let p: ReturnType<typeof plan>;
  try {
    checkFlags(a);
    p = plan(a);
  } catch (e) {
    if (e instanceof UsageError) {
      process.stderr.write(`${e.message}\n`);
      return 2;
    }
    throw e;
  }
  const only = p.only;
  // the store record follows a move, so that the start which follows it is not refused
  const moved = (ok: boolean, to: 'mongo' | 'postgres'): void => {
    const warning = ok ? recordDocumentsMove(env, to) : undefined;
    if (warning) process.stderr.write(`${warning}\n`);
  };
  const cfg = loadConfig(env);
  // drain only touches MongoDB: it runs inside the application container, which has no migrate login
  const rt = await MigrationRuntime.open(
    a.cmd === 'drain'
      ? {
          ...cfg,
          pgImportUrl: '',
          pgMigrateUrl: '',
          pgNodeUrl: undefined,
        }
      : cfg,
  );
  try {
    switch (a.cmd) {
      case 'preflight': {
        const r = await preflight(rt, {
          allowClients: a.flags.has('allow-clients'),
          log: (m) => {
            log('preflight', { m });
          },
        });
        out(r);
        return r.ok ? 0 : 1;
      }
      case 'schema': {
        await runMigrateJob(rt, (m) => {
          log('schema', { m });
        });
        out({ ok: true });
        return 0;
      }
      case 'bulk': {
        const js = await JobState.attach(rt);
        try {
          await bulk(rt, js, {
            ...(only ? { only } : {}),
            ...(p.stopAfterBatches !== undefined
              ? { stopAfterBatches: p.stopAfterBatches }
              : {}),
            log,
          });
        } catch (e) {
          if (e instanceof StoppedForTest) {
            out({ ok: false, stopped: e.message });
            return 1;
          }
          throw e;
        }
        out({ ok: true, job: js.id, progress: js.progress });
        return 0;
      }
      case 'follow': {
        const js = await JobState.attach(rt);
        if (a.sub === 'start') {
          await followStart(rt, js);
          out({ ok: true, job: js.id });
          return 0;
        }
        const ac = new AbortController();
        const onSignal = (): void => {
          ac.abort();
        };
        process.once('SIGTERM', onSignal);
        process.once('SIGINT', onSignal);
        try {
          const r = await follow(rt, js, {
            untilIdleMs: p.idleMs,
            stop: ac.signal,
            log,
          });
          out({ ok: true, ...r });
          return 0;
        } finally {
          // a handler left behind would hold the process after the command, and a second command would add another
          process.off('SIGTERM', onSignal);
          process.off('SIGINT', onSignal);
        }
      }
      case 'post_load': {
        const r = await postLoad(rt, (m) => {
          log('post_load', { m });
        });
        out(r);
        return r.ok ? 0 : 1;
      }
      case 'verify': {
        if (a.flags.has('incremental')) {
          const r = await onlineVerify(rt, {
            ...(p.sample !== undefined ? { sample: p.sample } : {}),
            log,
          });
          out(r);
          return r.ok ? 0 : 1;
        }
        const r = await verifyAll(rt, {
          ...(only ? { only } : {}),
          ...(p.sample !== undefined ? { sample: p.sample } : {}),
          log,
        });
        out(r);
        return r.ok ? 0 : 1;
      }
      case 'drain': {
        if (a.flags.has('cancel')) {
          const changed = await cancelDrain(rt);
          out({ ok: true, changed, fence: (await readMongoFence(rt)).mode });
          return 0;
        }
        const r = await drain(rt, {
          waitMs: p.waitMs,
          force: a.flags.has('force'),
          confirmArmed: a.flags.has('confirm-fence-armed'),
          log,
        });
        out(r);
        return r.ok ? 0 : 1;
      }
      case 'migrate': {
        if (a.flags.has('online')) {
          const r = await onlineStart(rt, {
            dryRun: a.flags.has('dry-run'),
            ...(p.sample !== undefined ? { sample: p.sample } : {}),
            log,
          });
          out(r);
          return r.ok ? 0 : 1;
        }
        const r = await migrateOffline(rt, {
          dryRun: a.flags.has('dry-run'),
          allowWriters:
            a.flags.has('allow-clients') || a.flags.has('allow-writers'),
          log,
        });
        moved(r.ok && !a.flags.has('dry-run'), 'postgres');
        out(r);
        return r.ok ? 0 : 1;
      }
      case 'cutover': {
        const secs = (k: string, d: number): number =>
          (p.secs[k] ?? d / 1000) * 1000;
        const r = await cutover(rt, {
          log,
          dryRun: a.flags.has('dry-run'),
          drainWaitMs: secs('drain-wait', 300_000),
          force: a.flags.has('force-drain'),
          maxFreezeMs: secs('max-freeze', 600_000),
          graceMs: secs('grace', 10_000),
          lagMaxMs: secs('max-lag', 5_000),
          fenceArmed: a.flags.has('fence-armed'),
          shadowClean: a.flags.has('shadow-clean'),
          ...(p.failAt !== undefined && env.MIGRATE_TEST_HOOKS === '1'
            ? { failAt: p.failAt }
            : {}),
          ...(p.runJob !== undefined
            ? {
                hold: { runJob: String(p.runJob), input: process.stdin },
                onForced: () => process.exit(EX_TEMPFAIL),
              }
            : {}),
        });
        moved(r.ok && !a.flags.has('dry-run'), 'postgres');
        out(r);
        return cutoverExit(r);
      }
      case 'unfreeze': {
        // whether a cut is held is known only from PostgreSQL: without the migrate login this process cannot tell, so it does not unfreeze
        if (!rt.cfg.pgMigrateUrl) {
          process.stderr.write(
            '`unfreeze` checks that no cut-over is held: set PG_MIGRATE_URL\n',
          );
          return 2;
        }
        const r = await unlessHeld(rt, () => unfreeze(rt));
        if (r.held) {
          out({
            ok: false,
            message:
              'a cut-over is held on this store: it unfreezes MongoDB itself when it ends; stop it instead',
          });
          return 1;
        }
        out({
          ok: true,
          changed: r.value,
          fence: (await readMongoFence(rt)).mode,
        });
        return 0;
      }
      case 'reverse': {
        // loaded when used: the reverse path brings in every Mongoose model of the application, which no other command needs
        const { reverseFollow } = await import('./reverse-follow');
        const js = await JobState.attach(rt);
        const ac = new AbortController();
        const onSignal = (): void => {
          ac.abort();
        };
        process.once('SIGTERM', onSignal);
        process.once('SIGINT', onSignal);
        try {
          const r = await reverseFollow(rt, js, {
            untilIdleMs: p.idleMs,
            stop: ac.signal,
            log,
          });
          out({ ok: true, ...r });
          return 0;
        } finally {
          process.off('SIGTERM', onSignal);
          process.off('SIGINT', onSignal);
        }
      }
      case 'rollback': {
        if (a.flags.has('online')) {
          const { rollbackOnline } = await import('./reverse-follow');
          const r = await rollbackOnline(rt, {
            log,
            maxFreezeMs: (p.secs['max-freeze'] ?? 900) * 1000,
            ...(p.failAt !== undefined && env.MIGRATE_TEST_HOOKS === '1'
              ? { failAt: p.failAt }
              : {}),
            ...(p.sample !== undefined ? { sample: p.sample } : {}),
          });
          moved(r.ok, 'mongo');
          out(r);
          return r.ok ? 0 : 1;
        }
        const { rollback } = await import('./reverse');
        const r = await rollback(rt, {
          reverse: a.flags.has('reverse'),
          allowWriters:
            a.flags.has('allow-clients') || a.flags.has('allow-writers'),
          log,
        });
        moved(r.ok, 'mongo');
        out(r);
        return r.ok ? 0 : 1;
      }
      case 'reset': {
        const r = await reset(rt, {
          force: a.flags.has('force'),
          abandonRelease: a.flags.has('abandon-release'),
        });
        out(r);
        return r.ok ? 0 : 1;
      }
      case 'finalize': {
        const { finalize } = await import('./finalize');
        const r = await finalize(rt, { log });
        out(r);
        return r.ok ? 0 : 1;
      }
      case 'status': {
        const j = await JobState.latest(rt);
        // the import login is open only while a migration job runs (this move or the graph store's copy); open with none running means a
        // script was cut short
        const row = (
          await rt.migratePool.query<{ open: boolean; migrating: boolean }>(
            "SELECT rolcanlogin AS open, EXISTS (SELECT 1 FROM platform.jobs WHERE kind = ANY($1::text[]) AND status = 'running') AS migrating " +
              "FROM pg_roles WHERE rolname = 'pipeshub_import'",
            [MIGRATION_JOB_KINDS],
          )
        ).rows[0];
        const warning = importLoginWarning(
          row?.open === true,
          row?.migrating === true,
        );
        const warn = warning ? { warning } : {};
        out(j ? { ...j, ...warn } : { job: null, ...warn });
        return 0;
      }
      default:
        process.stderr.write(`${redact(HELP)}\n`);
        return 2;
    }
  } finally {
    await rt.close();
  }
}
