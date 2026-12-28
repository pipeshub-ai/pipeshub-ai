import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import type { CostEraser } from '../ports/cost-ledger';
import {
  HarnessConflictError,
  HarnessUnavailableError,
} from '../domain/errors';
import { DAY_MS } from '../domain/session-retention';
import {
  nextPrincipalStep,
  PRINCIPAL_ERASURES_PER_TICK,
  PrincipalErasureJob,
  UserErasureStep,
} from '../domain/principal-erasure';
import {
  ERASURE_ALERT_AFTER_FAILURES,
  erasureBackoffMs,
} from '../domain/session-erasure';
import {
  ConversationOwners,
  OrgDataStore,
  OrgDeletedAnnouncer,
  OrgQueryServiceEraser,
  OrgRedisEraser,
  PrincipalErasureJobStore,
  SandboxOrgEraser,
  SessionOwnerRecorder,
  UserControlPlaneEraser,
} from '../ports/principal-erasure';
import { SandboxReaper } from '../ports/sandbox-reaper';
import { SessionErasureQueue } from '../ports/session-erasure';
import type { CodingEnginePreferences } from '../ports/coding-engines';
import type { OrgMemberLookup } from '../ports/org-members';
import { ExecutionService } from './execution-service';
import { eraseUnsentPage, type UnsentUploads } from './unsent-uploads';
import type { WorkspaceService } from './workspace-service';
import {
  harnessLogMeta,
  HarnessLogger,
  silentHarnessLogger,
} from './harness-log';

/** One principal store's hook for a deleted org (C-14 PRINCIPAL_DATA_STORES). */
export interface OrgPrincipalEraser {
  store: string;
  /** How many items it erased, where the store counts them. */
  eraseOrg(orgId: string): Promise<unknown>;
}

/** What one step of a job answers: done (the job moves on), or wait until `at`. */
export type PrincipalErasureOutcome =
  | {
      kind: 'done';
      counts?: Record<string, number>;
      patch?: Partial<PrincipalErasureJob>;
    }
  | { kind: 'wait'; at: number; patch?: Partial<PrincipalErasureJob> };

/**
 * The steps of an org's erasure job (`kind: 'org'`): the built-in ones
 * (`ImmediateOrgErasureSteps`) unless an extension supplies its own through
 * `HarnessEdition.orgErasure`.
 */
export interface OrgErasureSteps {
  /** Runs the job's current step; idempotent, as every step is. */
  run(job: PrincipalErasureJob, now: number): Promise<PrincipalErasureOutcome>;
}

/** What an org's erasure steps are built from: the org's stores and the services that erase it. */
export interface OrgErasureParts<Tx> {
  jobs: PrincipalErasureJobStore<Tx>;
  org: OrgDataStore<Tx>;
  sessions: SessionErasureQueue<Tx>;
  executions: Pick<ExecutionService, 'control'>;
  reaper: SandboxReaper | null;
  sandboxes: SandboxOrgEraser | null;
  queryService: OrgQueryServiceEraser | null;
  principals: readonly OrgPrincipalEraser[];
  redis: OrgRedisEraser | null;
  announcer: OrgDeletedAnnouncer | null;
  transaction: <T>(work: (tx: Tx) => Promise<T>) => Promise<T>;
  logger: HarnessLogger;
}

/** How long an org job waits, where no org steps are bound, before it is looked at again. */
export const ORG_JOB_WITHOUT_STEPS_WAIT_MS = DAY_MS;

export interface PrincipalErasureDependencies<Tx> {
  jobs: PrincipalErasureJobStore<Tx>;
  /** Null: org jobs wait, as no step of theirs runs where this runner is built. */
  orgSteps: OrgErasureSteps | null;
  recorder: SessionOwnerRecorder<Tx> | null;
  unsent: UnsentUploads | null;
  /** Whether the account is live (restored since, or not marked deleted yet); absent: no user records here. */
  members?: OrgMemberLookup | null;
  /** Absent: no control plane in this deployment, so the user owns nothing there. */
  controlPlane?: UserControlPlaneEraser | null;
  /** A deleted person's spend rows; absent: none are kept here. */
  costs?: Pick<CostEraser, 'eraseUser'> | null;
  /** The moved conversations' workspaces, reopened to their new owner; absent: no workspaces here. */
  ownerWorkspaces?: Pick<WorkspaceService, 'reopenRetired'> | null;
  /** The moved conversations' current owners; absent: each transfer's recipient stands for it. */
  conversationOwners?: ConversationOwners | null;
  /** The person's default-chat coding engine (ENGPICK); absent: no coding engines here. */
  engineChoices?: Pick<CodingEnginePreferences, 'eraseUser'> | null;
  transaction: <T>(work: (tx: Tx) => Promise<T>) => Promise<T>;
  logger?: HarnessLogger;
}

type Outcome = PrincipalErasureOutcome;

/** Unsent-upload pages one pass reads. */
const UNSENT_PAGES = 20;

/**
 * How long after the deletion the person's own data is looked at: the job is written before the account is marked
 * deleted, and a message sent just before is written by then, so its files count as carried.
 */
export const UNSENT_SETTLE_MS = 5 * 60_000;

/**
 * How long after the deletion an account that is live may still be marked deleted: the job is written first, and the
 * deletion's later steps have no limit of their own. Until then the job looks again; after it, the account was restored
 * (or never deleted) and keeps its data. A new deletion starts this anew.
 */
export const LIVE_ACCOUNT_LIMIT_MS = DAY_MS;
export const LIVE_ACCOUNT_RECHECK_MS = 15 * 60_000;

/** The steps that erase what the person holds; the ones before them finish the conversations that moved. */
const PERSONAL_STEPS: ReadonlySet<string> = new Set<UserErasureStep>([
  'unsent_uploads',
  'control_plane',
  'cost_ledger',
  'engine_choices',
]);

const errorType = (error: unknown): string =>
  error instanceof Error ? error.name : typeof error;

/** The job as its running step last wrote it. */
interface StepProgress {
  job: PrincipalErasureJob;
}

/** A user job's `cursor` at `owner_workspaces`: the index of the next transfer (absent or unreadable: the first). */
const transferCursor = (cursor: string | null): number => {
  const index = cursor === null ? 0 : Number(cursor);
  return Number.isSafeInteger(index) && index >= 0 ? index : 0;
};

const add = (
  into: Record<string, number>,
  more: Record<string, number> | undefined,
): Record<string, number> => {
  const sum = { ...into };
  for (const [name, value] of Object.entries(more ?? {})) {
    sum[name] = (sum[name] ?? 0) + value;
  }
  return sum;
};

/**
 * Org and user deletions after their request (CLEANUP-G1, G2), one step at a
 * time: a user's steps are built in, an org's come from `orgSteps`. Every step is idempotent and the job's step is written only by the
 * step it was read at, so a crash anywhere resumes at the step it was in and a
 * job removed meanwhile wins over a pass in flight. No network call
 * runs inside a transaction.
 */
export class PrincipalErasureRunner<Tx> {
  private readonly logger: HarnessLogger;

  constructor(private readonly deps: PrincipalErasureDependencies<Tx>) {
    this.logger = deps.logger ?? silentHarnessLogger;
  }

  /** The due jobs, each run until it waits; how many steps finished. */
  async tick(now: number): Promise<number> {
    let finished = 0;
    for (const job of await this.deps.jobs.due(
      now,
      PRINCIPAL_ERASURES_PER_TICK,
    )) {
      // The job row names the org it erases from; each job runs as that org.
      finished += await forEnumeratedOrg(
        job.orgId,
        'agent-harness.principal-erasure',
        () => this.run(job, now),
      );
    }
    return finished;
  }

  async run(start: PrincipalErasureJob, now: number): Promise<number> {
    let job = start;
    let finished = 0;
    for (;;) {
      const step = job.step;
      // What the step itself wrote before it failed (a journaled move, a reopened workspace) stays written.
      const progress: StepProgress = { job };
      let outcome: Outcome;
      try {
        outcome = await this.step(job, now, progress);
      } catch (error) {
        const failures = job.failures + 1;
        const failed = {
          ...progress.job,
          failures,
          nextAttemptAt: now + erasureBackoffMs(failures),
          lastErrorType: errorType(error),
        };
        await this.deps.jobs.writeProgress(failed, step);
        const fields = harnessLogMeta('principal_erasure.retry', {
          ...this.ids(job),
          step,
          failures,
          errorType: errorType(error),
          retryInMs: erasureBackoffMs(failures),
        });
        // As session erasure: a step stuck this long holds the later steps (and, at `owner_workspaces`, the new
        // owner's files), so it is raised to the operator; it is still retried.
        if (failures >= ERASURE_ALERT_AFTER_FAILURES) {
          this.logger.error('principal_erasure.retry', fields);
        } else {
          this.logger.warn('principal_erasure.retry', fields);
        }
        return finished;
      }
      if (outcome.kind === 'wait') {
        await this.deps.jobs.writeProgress(
          { ...job, ...outcome.patch, failures: 0, nextAttemptAt: outcome.at },
          step,
        );
        return finished;
      }
      finished += 1;
      const next = nextPrincipalStep(job);
      const counts = add(job.counts, outcome.counts);
      this.logger.info(
        'principal_erasure.step_done',
        harnessLogMeta('principal_erasure.step_done', {
          ...this.ids(job),
          step,
          ...outcome.counts,
        }),
      );
      if (next === null) {
        await this.deps.jobs.remove(job);
        this.logger.info(
          'principal_erasure.completed',
          harnessLogMeta('principal_erasure.completed', {
            ...this.ids(job),
            ...counts,
          }),
        );
        return finished;
      }
      const advanced: PrincipalErasureJob = {
        ...job,
        ...outcome.patch,
        step: next,
        counts,
        failures: 0,
        nextAttemptAt: now,
        lastErrorType: null,
      };
      if (!(await this.deps.jobs.writeProgress(advanced, step)))
        return finished;
      job = advanced;
    }
  }

  private ids(job: PrincipalErasureJob): {
    kind: string;
    orgId: string;
    userId: string | null;
  } {
    return { kind: job.kind, orgId: job.orgId, userId: job.userId };
  }

  private step(
    job: PrincipalErasureJob,
    now: number,
    progress: StepProgress,
  ): Promise<Outcome> {
    if (job.kind === 'org') return this.orgStep(job, now);
    const steps: Record<
      UserErasureStep,
      (job: PrincipalErasureJob) => Promise<Outcome>
    > = {
      journal_transfers: (j) => this.journalTransfers(j, progress),
      owner_workspaces: (j) => this.ownerWorkspaces(j, progress),
      unsent_uploads: (j) => this.unsentUploads(j, now),
      control_plane: (j) => this.controlPlane(j),
      cost_ledger: async (j) => {
        const costs = this.deps.costs;
        if (costs === undefined || costs === null || j.userId === null) {
          return { kind: 'done' };
        }
        return {
          kind: 'done',
          counts: { costRows: await costs.eraseUser(j.orgId, j.userId) },
        };
      },
      engine_choices: async (j) => {
        const choices = this.deps.engineChoices;
        if (choices === undefined || choices === null || j.userId === null) {
          return { kind: 'done' };
        }
        return {
          kind: 'done',
          counts: { engineChoices: await choices.eraseUser(j.orgId, j.userId) },
        };
      },
    };
    // The step comes from the stored job, which may name one this build does not know.
    const run = (steps as Partial<typeof steps>)[job.step as UserErasureStep];
    if (run === undefined) {
      throw new HarnessConflictError(
        'INVALID_TRANSITION',
        `A user erasure has no step ${job.step}`,
      );
    }
    return PERSONAL_STEPS.has(job.step)
      ? this.ofDeletedPerson(job, now, run)
      : run(job);
  }

  /**
   * A step that erases what the person holds, run once the deletion has settled and only while the account is
   * deleted. A live one keeps its data: its deletion may still be on its way, so the step waits for it
   * (`LIVE_ACCOUNT_LIMIT_MS`); after that each of these steps is passed over and the job ends.
   */
  private async ofDeletedPerson(
    job: PrincipalErasureJob,
    now: number,
    erase: (job: PrincipalErasureJob) => Promise<Outcome>,
  ): Promise<Outcome> {
    const { members, unsent } = this.deps;
    const settled = job.requestedAt + UNSENT_SETTLE_MS;
    if ((members ?? unsent) !== null && now < settled)
      return { kind: 'wait', at: settled };
    if (
      job.userId !== null &&
      (await members?.isMember(job.orgId, job.userId)) === true
    ) {
      if (now < job.requestedAt + LIVE_ACCOUNT_LIMIT_MS)
        return { kind: 'wait', at: now + LIVE_ACCOUNT_RECHECK_MS };
      this.logger.info(
        'principal_erasure.account_live',
        harnessLogMeta('principal_erasure.account_live', {
          ...this.ids(job),
          step: job.step,
        }),
      );
      return { kind: 'done' };
    }
    return erase(job);
  }

  /** An org job runs its org steps; with none bound, it is left as it is and looked at again later. */
  private orgStep(job: PrincipalErasureJob, now: number): Promise<Outcome> {
    if (this.deps.orgSteps !== null) return this.deps.orgSteps.run(job, now);
    this.logger.warn(
      'principal_erasure.no_org_steps',
      harnessLogMeta('principal_erasure.no_org_steps', {
        ...this.ids(job),
        step: job.step,
      }),
    );
    return Promise.resolve({
      kind: 'wait',
      at: now + ORG_JOB_WITHOUT_STEPS_WAIT_MS,
    });
  }

  private async journalTransfers(
    job: PrincipalErasureJob,
    progress: StepProgress,
  ): Promise<Outcome> {
    const recorder = this.deps.recorder;
    const userId = job.userId;
    if (recorder === null || userId === null) return { kind: 'done' };
    let current = job;
    for (
      let index = current.journaled;
      index < current.transfers.length;
      index += 1
    ) {
      const transfer = current.transfers[index];
      if (transfer === undefined) break;
      const step = current.step;
      const next = { ...current, journaled: index + 1 };
      // The event and the progress commit together, so a crash journals each move once.
      const saved = await this.deps.transaction(async (tx) => {
        await recorder.ownerChanged(
          job.orgId,
          transfer.sessionId,
          { by: job.by, fromUserId: userId, toUserId: transfer.to },
          tx,
        );
        if (!(await this.deps.jobs.writeProgress(next, step, tx))) {
          throw new HarnessConflictError(
            'INVALID_TRANSITION',
            'The user erasure moved on',
          );
        }
        return true;
      });
      if (saved) {
        current = next;
        progress.job = next;
      }
    }
    return {
      kind: 'done',
      counts: { ownersChanged: current.transfers.length },
      patch: { journaled: current.journaled },
    };
  }

  /**
   * Each moved conversation's workspace, retired when it moved, loses its tree's manifests, fork and skill-bundle
   * heads and write leases, and opens, empty, to the admin it moved to. The sealed file objects and the session's key
   * stay. Progress (`cursor`: the next transfer) and counts are written after each conversation, so a retry resumes
   * there and keeps what earlier passes counted. A failure is retried; until then nobody reaches those files.
   */
  private async ownerWorkspaces(
    job: PrincipalErasureJob,
    progress: StepProgress,
  ): Promise<Outcome> {
    const workspaces = this.deps.ownerWorkspaces;
    if (job.transfers.length === 0) return { kind: 'done' };
    // Unlike an optional store, a missing one here leaves every moved conversation's files held: the step is
    // retried (and raised to an error after a few tries), never passed as done.
    if (workspaces === undefined || workspaces === null) {
      throw new HarnessUnavailableError(
        'The workspaces of the moved conversations cannot be reopened here',
      );
    }
    let current = job;
    let pass: Record<string, number> = {};
    for (
      let index = transferCursor(current.cursor);
      index < current.transfers.length;
      index += 1
    ) {
      const transfer = current.transfers[index];
      if (transfer === undefined) break;
      // A root moved before roots were retired is retired here to the principal given. Two such moves of one
      // conversation leave two jobs, and the older one may run first: naming its own recipient would lock out the
      // owner the later move made. A conversation that is gone has no owner left to lock out.
      const owner =
        (await this.deps.conversationOwners?.ownerOf(
          job.orgId,
          transfer.sessionId,
        )) ?? transfer.to;
      const reopened = await workspaces.reopenRetired(
        job.orgId,
        transfer.sessionId,
        owner,
      );
      const counts = {
        workspacesReopened: reopened.reopened ? 1 : 0,
        workspaceManifests: reopened.manifests,
        workspaceForks: reopened.workspaces,
      };
      const next = {
        ...current,
        cursor: String(index + 1),
        counts: add(current.counts, counts),
      };
      if (!(await this.deps.jobs.writeProgress(next, current.step))) {
        throw new HarnessConflictError(
          'INVALID_TRANSITION',
          'The user erasure moved on',
        );
      }
      current = next;
      progress.job = next;
      pass = add(pass, counts);
    }
    // The runner adds `counts` to the counts it read, which already hold what earlier passes wrote.
    return { kind: 'done', counts: pass, patch: { cursor: null } };
  }

  private async controlPlane(job: PrincipalErasureJob): Promise<Outcome> {
    const eraser = this.deps.controlPlane;
    if (eraser === undefined || eraser === null || job.userId === null) {
      return { kind: 'done' };
    }
    const erased = await eraser.eraseUser(job.orgId, job.userId);
    return {
      kind: 'done',
      counts: {
        cpInstallations: erased.installations,
        cpBindings: erased.bindings,
        cpGrants: erased.grants,
      },
    };
  }

  private async unsentUploads(
    job: PrincipalErasureJob,
    now: number,
  ): Promise<Outcome> {
    const unsent = this.deps.unsent;
    if (unsent === null || job.userId === null) return { kind: 'done' };
    let after: string | null = null;
    let erased = 0;
    for (let page = 0; page < UNSENT_PAGES; page += 1) {
      const { erased: gone, next } = await eraseUnsentPage(
        unsent,
        job.orgId,
        now + 1,
        after,
        job.userId,
      );
      erased += gone;
      if (next === null) break;
      after = next;
    }
    return { kind: 'done', counts: { unsentUploads: erased } };
  }
}
