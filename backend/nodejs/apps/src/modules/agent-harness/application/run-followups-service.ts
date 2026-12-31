import { HarnessNotFoundError } from '../domain/errors';
import {
  AnswerChoices,
  answerChoiceRecordIds,
  Followup,
  followupsOf,
  MAX_FOLLOWUPS_WAIT_MS,
  readableAnswerChoices,
} from '../domain/followups';
import { RecordReadAccess } from '../ports/record-access';
import { CheckedSource, sourceKey } from '../projection/citation-source';
import { SessionExecutionScope } from '../ports/chat-session-repository';
import { LiveBus, LiveBusSubscription } from '../ports/live-bus';
import { ActivityFrame } from '../projection/activity';
import { RunReader } from './harness-authority';
import {
  harnessLogMeta,
  HarnessLogger,
  silentHarnessLogger,
} from './harness-log';
import { SessionRunService } from './session-run-service';
import type { OwnRunViews } from './own-answers';

const STORE_POLL_MS = 1_000;

export interface FollowupTimers {
  setTimeout(callback: () => void, ms: number): unknown;
  clearTimeout(handle: unknown): void;
}

const systemTimers: FollowupTimers = {
  setTimeout: (callback, ms) => setTimeout(callback, ms).unref(),
  clearTimeout: (handle) => {
    clearTimeout(handle as NodeJS.Timeout);
  },
};

export interface RunFollowupsDependencies {
  runs: Pick<SessionRunService, 'streamAccess'>;
  executions: RunReader;
  /** The activity bus, whose `followups` frame wakes a waiting read; absent: the store is polled. */
  bus: LiveBus<ActivityFrame> | null;
  /**
   * Which records the reader may read now, for the options of a block of answer choices that name one. Absent: no
   * option that names a record is shown (fail closed).
   */
  recordAccess?: RecordReadAccess;
  timers?: FollowupTimers;
  /** Whether a finished run still shows its actor its answer; absent: always. */
  ownRuns?: Pick<OwnRunViews, 'hidden'>;
  logger?: HarnessLogger;
}

/**
 * A completed run's suggested next questions for its owner (UX5). The worker
 * stores them after the run's terminal commit, so a client that saw the run
 * end may wait a little for them; anyone but the run's actor is told the run
 * is not found, as on the activity panel.
 */
export class RunFollowupsService {
  private readonly timers: FollowupTimers;
  private readonly logger: HarnessLogger;

  constructor(private readonly deps: RunFollowupsDependencies) {
    this.timers = deps.timers ?? systemTimers;
    this.logger = deps.logger ?? silentHarnessLogger;
  }

  async read(
    scope: SessionExecutionScope,
    runId: string,
    waitMs: number,
    signal?: AbortSignal,
    authorization?: string,
  ): Promise<ReadFollowups> {
    const { run, access } = await this.deps.runs.streamAccess(scope, runId);
    if (access.audience !== 'owner') throw new HarnessNotFoundError();
    // The suggestions are made from the answer: none once the chat hides it.
    if ((await this.deps.ownRuns?.hidden(run)) === true) return NONE;
    const stored = run.followups ?? [];
    const settled = run.status === 'failed' || run.status === 'cancelled';
    if (stored.length > 0 || run.answerChoices !== undefined || settled || waitMs <= 0) {
      return this.asRead(stored, run.answerChoices, run.orgId, runId, authorization);
    }
    const found = await new FollowupsWait(
      this.deps,
      this.timers,
      this.logger,
      run.orgId,
      runId,
      Math.min(waitMs, MAX_FOLLOWUPS_WAIT_MS),
      signal,
    ).result;
    if (found.length === 0) return NONE;
    // Asked again after the wait: the run may have ended meanwhile, and its answer be hidden. The bus carries only the
    // questions, so the block is read from the run as stored.
    const now = await this.deps.executions
      .get(run.orgId, runId)
      .catch(() => null);
    if (now === null) return this.deps.ownRuns === undefined ? { followups: found } : NONE;
    if ((await this.deps.ownRuns?.hidden(now)) === true) return NONE;
    return this.asRead(found, now.answerChoices, run.orgId, runId, authorization);
  }

  /**
   * What this reader sees: the questions as stored, and a block of choices with only the options whose record the
   * reader can read (checked now, with their own credential), gone when none is left. A check that cannot answer
   * shows no option that names a record, and the read says so (`recordAccessUnchecked`) without saying which.
   */
  private async asRead(
    followups: Followup[],
    block: AnswerChoices | undefined,
    orgId: string,
    runId: string,
    authorization: string | undefined,
  ): Promise<ReadFollowups> {
    const named = answerChoiceRecordIds(block);
    const readable = new Set<string>();
    let unchecked = false;
    if (named.length > 0) {
      const sources: CheckedSource[] = [...new Set(named)].map((recordId) => ({
        kind: 'indexed',
        recordId,
      }));
      try {
        if (
          this.deps.recordAccess === undefined ||
          authorization === undefined
        ) {
          throw new Error('no record check');
        }
        const decided = await this.deps.recordAccess.decide({
          authorization,
          sources,
        });
        for (const source of sources) {
          if (source.kind !== 'indexed') continue;
          const verdict = decided.get(sourceKey(source));
          if (verdict === 'readable') readable.add(source.recordId);
          // Neither readable nor refused: the check did not decide it.
          else if (verdict === undefined) unchecked = true;
        }
      } catch (error) {
        unchecked = true;
        this.logger.warn(
          'followups.choices_unchecked',
          harnessLogMeta('followups.choices_unchecked', {
            orgId,
            runId,
            errorType: error instanceof Error ? error.name : typeof error,
          }),
        );
      }
    }
    const answerChoices = readableAnswerChoices(block, {
      owner: true,
      readable: (recordId) => readable.has(recordId),
    });
    return {
      followups,
      ...(answerChoices !== undefined && { answerChoices }),
      ...(unchecked && { recordAccessUnchecked: true as const }),
    };
  }
}

/** A run's follow-ups as one reader is given them. */
export interface ReadFollowups {
  followups: Followup[];
  answerChoices?: AnswerChoices;
  /** Options of the block were hidden because the access check got no answer for them. */
  recordAccessUnchecked?: true;
}

const NONE: ReadFollowups = Object.freeze({ followups: [] }) as ReadFollowups;

/** One waiting read: answered by the store, a `followups` frame, or the deadline. */
class FollowupsWait {
  readonly result: Promise<Followup[]>;
  private resolve!: (followups: Followup[]) => void;
  private done = false;
  private reading = false;
  private sub: LiveBusSubscription | null = null;
  private poll: unknown = null;
  private deadline: unknown = null;

  constructor(
    private readonly deps: RunFollowupsDependencies,
    private readonly timers: FollowupTimers,
    private readonly logger: HarnessLogger,
    private readonly orgId: string,
    private readonly runId: string,
    waitMs: number,
    private readonly signal: AbortSignal | undefined,
  ) {
    this.result = new Promise((resolve) => {
      this.resolve = resolve;
    });
    if (signal?.aborted === true) {
      this.finish([]);
      return;
    }
    signal?.addEventListener('abort', this.onAbort);
    this.deadline = timers.setTimeout(() => {
      void this.check(true);
    }, waitMs);
    void this.start();
  }

  private readonly onAbort = (): void => {
    this.finish([]);
  };

  private async start(): Promise<void> {
    const bus = this.deps.bus;
    if (bus !== null) {
      try {
        const retained = await bus.read(this.runId);
        if (this.done) return;
        const offered = this.offered(retained.deltas);
        if (offered !== null) {
          await this.wake(offered);
          return;
        }
        this.sub = bus.follow(
          this.runId,
          retained.cursor,
          (frames) => {
            const late = this.offered(frames);
            if (late !== null) void this.wake(late);
          },
          (error) => {
            this.busDown(error);
          },
        );
      } catch (error) {
        this.busDown(error);
      }
    }
    // Stored between the first read and the follow.
    await this.check(false);
    this.schedulePoll();
  }

  private offered(frames: readonly ActivityFrame[]): Followup[] | null {
    for (const frame of frames) {
      if (frame.kind !== 'followups') continue;
      const followups = followupsOf(frame.data);
      if (followups !== null) return followups;
    }
    return null;
  }

  /** The store is the authority; the frame's items answer if the worker published before storing. */
  private async wake(offered: Followup[]): Promise<void> {
    const stored = await this.stored();
    this.finish(stored.length > 0 ? stored : offered);
  }

  private schedulePoll(): void {
    if (this.done) return;
    this.poll = this.timers.setTimeout(() => {
      this.poll = null;
      void this.check(false).then(() => {
        this.schedulePoll();
      });
    }, STORE_POLL_MS);
  }

  private async check(final: boolean): Promise<void> {
    if (this.done || (this.reading && !final)) return;
    this.reading = true;
    try {
      const stored = await this.stored();
      if (stored.length > 0 || final) this.finish(stored);
    } finally {
      this.reading = false;
    }
  }

  private async stored(): Promise<Followup[]> {
    try {
      const run = await this.deps.executions.get(this.orgId, this.runId);
      return run?.followups ?? [];
    } catch (error) {
      this.logger.warn(
        'followups.read_failed',
        harnessLogMeta('followups.read_failed', {
          orgId: this.orgId,
          runId: this.runId,
          errorType: error instanceof Error ? error.name : typeof error,
        }),
      );
      return [];
    }
  }

  private busDown(error: unknown): void {
    this.sub?.close();
    this.sub = null;
    this.logger.warn(
      'followups.livebus_unavailable',
      harnessLogMeta('followups.livebus_unavailable', {
        orgId: this.orgId,
        runId: this.runId,
        errorType: error instanceof Error ? error.name : typeof error,
        choice: 'poll_store',
      }),
    );
  }

  private finish(followups: Followup[]): void {
    if (this.done) return;
    this.done = true;
    this.sub?.close();
    this.sub = null;
    if (this.poll !== null) this.timers.clearTimeout(this.poll);
    if (this.deadline !== null) this.timers.clearTimeout(this.deadline);
    this.signal?.removeEventListener('abort', this.onAbort);
    this.resolve(followups);
  }
}
