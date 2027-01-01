/**
 * Migration state lives in `platform.jobs` (kind `docstore_migration`): one running job per install, progress as JSON. The migrate
 * login starts and ends the job and reads it back; the jobs login saves progress. Every command can be run again: it attaches to
 * the running job and continues from the checkpoints in `progress`.
 */
import type { MigrationRuntime } from './runtime';

export const JOB_KIND = 'docstore_migration';

/** Every job kind that keeps the import login open while it runs: this move, and the graph store's copy. Same list as `MIGRATION_JOBS`
 * in backend/db/surface.py, whose check admits the login only while one of them runs. */
export const MIGRATION_JOB_KINDS: readonly string[] = [
  JOB_KIND,
  'graph_migration',
];

/** Advisory lock key that orders a `reset` against the batches of a running copy (see JobState.guardWrite). */
export const COPY_LOCK_KEY = 7_041_201;

export interface CollectionProgress {
  state: 'pending' | 'running' | 'done';
  /** Last `_id` copied (hex). With `ranges`, each range keeps its own and this one stays null until all are done. */
  last: string | null;
  /** A big collection copied by parallel workers: `_id` ranges (`from` exclusive, `to` inclusive), each with its own checkpoint. */
  ranges?: Array<{
    from: string | null;
    to: string | null;
    last: string | null;
    done: boolean;
  }>;
  copied: number;
  skipped: number;
  /** The first documents the copy left out (id to reason), so that the verifier lists them instead of reporting them missing. */
  skippedIds?: Record<string, string>;
  /** Rows written per table (cumulative; rows found already present are not counted). */
  rows: Record<string, number>;
}

export interface Progress {
  version: 1;
  phase: string;
  /** What the operator asked for, so a restart does the same: `offline`/`online`. */
  mode?: 'offline' | 'online';
  collections: Record<string, CollectionProgress>;
  schema?: { appliedAt: string };
  postLoad?: { appliedAt: string };
  preflight?: { at: string; ok: boolean; red: number };
  /** The reverse follower after the flip: the last change-log id applied, how many rows, and how far behind the last one was. */
  reverse?: {
    /** the last transaction id whose log rows were written back */ cursor: string;
    applied: number;
    /** Behind PostgreSQL by this much at the last batch; `alarm` is set above the alarm limit (`status` shows both). */
    lagMs: number;
    alarm?: boolean;
    /**
     * Ids by collection that were taken out of MongoDB for another document's sake by a write that has not ended: the log may not name
     * them, so the next run writes them back first.
     */
    owed?: Record<string, string[]>;
  };
  follow?: {
    resumeToken: unknown;
    appliedUntil: string | null;
    events: number;
    /** Behind MongoDB by this much at the last batch; `alarm` is set above the alarm limit. */
    lagMs?: number;
    alarm?: boolean;
    /** Times the token had fallen out of the oplog and the copy was brought level by comparing. */
    resyncs?: number;
    /** A resync was started and has not ended clean: the position is new but the copy is not known to be level, so the next run compares again. */
    needsResync?: boolean;
  };
  /** `token`: the follower's position when the last clean verify pass began; the next incremental pass re-checks what changed after it. */
  verify?: { at: string; ok: boolean; diffs: number; token?: unknown };
  drain?: { at: string; stoppedRuns: number };
  outbox?: { copied: Record<string, number> };
  flip?: { at: string; backend: 'postgres' };
  /**
   * A rollback's release (written before any carrier lets go): `pending` names the carriers still to let go, and `end` says the job is to
   * end once they have (the rollback's own job). While either holds, only a rollback run again attaches (see `releaseHeld`).
   */
  release?: { pending: string[]; end: boolean };
  /** `reset --abandon-release` gave up a held release: when, and the carriers that were still to let go. */
  releaseAbandoned?: { at: string; pending: string[] };
  [k: string]: unknown;
}

/** JSON with the keys in a fixed order: PostgreSQL's jsonb hands them back in its own, so two texts of one value must compare equal. */
export const canon = (v: unknown): string =>
  JSON.stringify(v, (_k, x: unknown) =>
    x && typeof x === 'object' && !Array.isArray(x)
      ? Object.fromEntries(
          Object.entries(x).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)),
        )
      : x,
  );

/** What a rollback's release still holds the job for ('' when nothing): the carriers still to let go, or the job's end. */
export const releaseHeld = (p: Progress | undefined): string => {
  const r = p?.release;
  if (!r) return '';
  if (r.pending.length > 0) return r.pending.join(', ');
  return r.end ? 'the job is still to end' : '';
};

export const emptyProgress = (): Progress => ({
  version: 1,
  phase: 'new',
  collections: {},
});

/** Progress as stored: a JSON object whose `collections` is an object too. Anything else is refused, not merged into a fresh state. */
function toProgress(raw: unknown): Progress {
  const isObj = (x: unknown): boolean =>
    typeof x === 'object' && x !== null && !Array.isArray(x);
  if (raw === null || raw === undefined) return emptyProgress();
  const p = isObj(raw)
    ? { ...emptyProgress(), ...(raw as Partial<Progress>) }
    : null;
  if (!p || !isObj(p.collections))
    throw new Error('platform.jobs.progress is not a valid migration state');
  return p;
}

export class JobState {
  private constructor(
    private readonly rt: MigrationRuntime,
    readonly id: number,
    public progress: Progress,
  ) {}

  /** The running job, or null. */
  static async current(
    rt: MigrationRuntime,
  ): Promise<{ id: number; progress: Progress; status: string } | null> {
    const { rows } = await rt.migratePool.query<{
      id: string;
      status: string;
      progress: Progress | null;
    }>(
      'SELECT id::text AS id, status, progress FROM platform.jobs WHERE kind = $1 AND status = $2 ORDER BY id DESC LIMIT 1',
      [JOB_KIND, 'running'],
    );
    if (!rows[0]) return null;
    return {
      id: Number(rows[0].id),
      status: rows[0].status,
      progress: toProgress(rows[0].progress),
    };
  }

  /** The most recent job of the kind, running or not (for `status`). */
  static async latest(
    rt: MigrationRuntime,
  ): Promise<{ id: number; progress: Progress; status: string } | null> {
    const { rows } = await rt.migratePool.query<{
      id: string;
      status: string;
      progress: Progress | null;
    }>(
      'SELECT id::text AS id, status, progress FROM platform.jobs WHERE kind = $1 ORDER BY id DESC LIMIT 1',
      [JOB_KIND],
    );
    if (!rows[0]) return null;
    return {
      id: Number(rows[0].id),
      status: rows[0].status,
      progress: toProgress(rows[0].progress),
    };
  }

  /** Attaches to the running job or starts one. */
  static async attach(
    rt: MigrationRuntime,
    o: { releasing?: boolean } = {},
  ): Promise<JobState> {
    return (await JobState.attachOrStart(rt, o)).js;
  }

  /**
   * `attach`, saying whether this call started the job (the caller may then end it if its own work fails before it did anything). A job
   * a rollback left open for carriers that did not let go is attached only by that release (`releasing`): every other command refuses.
   */
  static async attachOrStart(
    rt: MigrationRuntime,
    o: {
      releasing?: boolean;
      /** Written in the first save of a job this call starts (such a job is never left running without it: it is cancelled instead). */
      initial?: Partial<Progress>;
      /** Tests: runs before that first save. */
      beforeSave?: () => void;
    } = {},
  ): Promise<{ js: JobState; created: boolean }> {
    const cur = await JobState.current(rt);
    const held = releaseHeld(cur?.progress);
    if (held && !o.releasing)
      throw new Error(
        `a rollback has not finished letting go of what the move held in PostgreSQL (${held}): run \`rollback\` again first`,
      );
    if (cur) {
      const js = new JobState(rt, cur.id, cur.progress);
      js.remember(cur.progress);
      return { js, created: false };
    }
    const { rows } = await rt.migratePool.query<{ id: string }>(
      'SELECT platform.job_start($1)::text AS id',
      [JOB_KIND],
    );
    const js = new JobState(rt, Number(rows[0]?.id), {
      ...emptyProgress(),
      ...o.initial,
    });
    try {
      o.beforeSave?.();
      await js.checkpoint();
    } catch (e) {
      await js.finish('cancelled').catch(() => undefined);
      throw e;
    }
    return { js, created: true };
  }

  private saving: Promise<void> = Promise.resolve();

  /**
   * Saves the progress (jobs login). Parallel workers share one progress object, so saves are queued: each one writes the state as it
   * is when its turn comes, and an older snapshot can never land after a newer one.
   */
  checkpoint(): Promise<void> {
    const next = this.saving.then(() => this.persist());
    this.saving = next.catch(() => undefined);
    return next;
  }

  /** The progress as each top-level key was last read from or written to the database, to tell what this process changed. */
  private seen = new Map<string, string>();

  private remember(p: Progress): void {
    this.seen = new Map(Object.entries(p).map(([k, v]) => [k, canon(v)]));
  }

  /**
   * Another command may be saving too (the follower runs while a verify or the cut-over does): what this process changed since it
   * last read is laid over what the database holds now, and what only the other changed is kept. (Two processes changing the same key
   * still race; the procedures do not do that.)
   */
  private async merged(): Promise<Progress> {
    const { rows } = await this.rt.migratePool.query<{
      progress: Progress | null;
    }>('SELECT progress FROM platform.jobs WHERE id = $1::bigint', [this.id]);
    const theirs: Progress = toProgress(rows[0]?.progress);
    for (const [k, v] of Object.entries(this.progress))
      if (canon(v) !== this.seen.get(k))
        (theirs as Record<string, unknown>)[k] = v;
    // adopt what only the other process changed; a key it did not change keeps this process's own object, because running code holds
    // references into it (a collection's progress, a range) and a copy would orphan them
    for (const k of Object.keys(theirs)) {
      const mine = canon((this.progress as Record<string, unknown>)[k]);
      const theirsNow = canon((theirs as Record<string, unknown>)[k]);
      if (mine === this.seen.get(k) && theirsNow !== this.seen.get(k))
        (this.progress as Record<string, unknown>)[k] = (
          theirs as Record<string, unknown>
        )[k];
    }
    return theirs;
  }

  private async persist(): Promise<void> {
    const text = JSON.stringify(await this.merged());
    await this.rt.jobs(async (_tx, k) => {
      const { rows } = await k.query<{ ok: boolean }>(
        '/* pipeshub:platform.job_checkpoint */ SELECT platform.job_checkpoint($1::bigint, $2::text) AS ok',
        [this.id, text],
      );
      if (!rows[0]?.ok)
        throw new Error(`job ${String(this.id)} is no longer running`);
    });
    this.remember(JSON.parse(text) as Progress);
  }

  /**
   * Called inside the unit that writes a batch. The unit holds a shared lock until it ends, then reads the job status: a `reset` that
   * has cancelled the job and then takes the exclusive lock waits for the units already writing and is waited for by none after, and a
   * unit that starts after the cancel sees it and stops before it writes. The status is read on another connection, after the lock.
   */
  async guardWrite(k: {
    query(sql: string, params?: unknown[]): Promise<unknown>;
  }): Promise<void> {
    await k.query(
      '/* pipeshub:migrate.copy_lock */ SELECT pg_advisory_xact_lock_shared($1)',
      [COPY_LOCK_KEY],
    );
    const { rows } = await this.rt.migratePool.query<{ status: string }>(
      'SELECT status FROM platform.jobs WHERE id = $1::bigint',
      [this.id],
    );
    if (rows[0]?.status !== 'running')
      throw new Error(`job ${String(this.id)} is no longer running`);
  }

  async finish(status: 'done' | 'failed' | 'cancelled'): Promise<void> {
    await this.rt.migratePool.query(
      'SELECT platform.job_finish($1::bigint, $2::text)',
      [this.id, status],
    );
  }
}
