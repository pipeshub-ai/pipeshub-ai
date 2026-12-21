import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { eraseAgentCallsForUser } from '../../../libs/middlewares/agent-call-hooks';
import { envSeconds, retentionMs } from '../../../libs/janitor/data-retention';
import { getActivityRepository } from '../../../libs/repositories/activity';
import { activeOrgIds } from '../../../libs/repositories/agent-harness/active-orgs';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { getCredentialRepository } from '../../../libs/repositories/credential';
import { getPictureRepository } from '../../../libs/repositories/picture';
import { getResetLinkRepository } from '../../../libs/repositories/reset-link';
import { getSemanticSearchRepository } from '../../../libs/repositories/semantic-search';
import { getSessionFamilyRepository } from '../../../libs/repositories/session-family';
import { getSlackUserLinkRepository } from '../../../libs/repositories/slack-user-link';
import { createUnitOfWork } from '../../../libs/repositories/doc-store';
import { docStore } from '../../../libs/repositories/store-select';
import type { Tx, UnitOfWork } from '../../../libs/repositories/uow';
import {
  getUserRepository,
  type UserDto,
  type UserPurgeState,
  type UserRepository,
} from '../../../libs/repositories/user';
import type {
  JanitorBatchResult,
  JanitorContext,
  JanitorTask,
} from '../../../libs/services/janitor/types';
import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { isReplicaSet } from '../../../libs/utils/replica-set';
import {
  appendEntityEvent,
  EventType,
  type Event,
} from '../services/entity_events.service';
import {
  pickHeir,
  settleProjectsForDataDelete,
} from '../services/user-lifecycle.service';

const NAME = 'userPurge';
const BATCH = 50;
const STAMP_BATCH = 500;
const DAY_MS = 24 * 3600_000;
/** After this many requests a failing purge is asked again only once a day. */
const MAX_FAST_ATTEMPTS = 10;

/** Where the connectors service writes its answer to a `userPurged` event. */
export const purgeResultKey = (orgId: string, userId: string): string =>
  `/services/janitor/${NAME}/results/${orgId}/${userId}`;

export interface PurgeResult {
  state: 'done' | 'busy' | 'refused' | 'failed' | 'dryRun';
  counts?: Record<string, number>;
  at?: number;
  error?: string;
  /** The personal connectors it sent to deletion; handed back with the next request, so a delete that failed is told apart. */
  deleting?: string[];
}

/** What an edition changes about erasing a person; the default is the shared behaviour. */
export interface UserPurgeHooks {
  /**
   * False keeps the account (it is not erased this run); a hook that reads a store answers with a promise. `signal`
   * aborts once the runner gives up on the batch; a check still running then counts as a failed attempt for the person.
   */
  eligible(user: UserDto, signal?: AbortSignal): boolean | Promise<boolean>;
  deleteCredential(user: UserDto): Promise<void>;
  afterPurge(user: UserDto): Promise<void>;
}

export const defaultUserPurgeHooks: UserPurgeHooks = {
  eligible: () => true,
  deleteCredential: (user) =>
    getCredentialRepository().deleteForUser(user._id, user.email),
  afterPurge: () => Promise.resolve(),
};

let installedHooks: UserPurgeHooks = defaultUserPurgeHooks;

/** An edition's own rules, installed once at boot (null restores the default); read on every use. */
export const installUserPurgeHooks = (hooks: UserPurgeHooks | null): void => {
  installedHooks = hooks ?? defaultUserPurgeHooks;
};

const installed: UserPurgeHooks = {
  eligible: (user, signal) => installedHooks.eligible(user, signal),
  deleteCredential: (user) => installedHooks.deleteCredential(user),
  afterPurge: (user) => installedHooks.afterPurge(user),
};

export interface UserPurgeDeps {
  kv: Pick<KeyValueStoreService, 'get' | 'delete'>;
  orgs: () => Promise<string[]>;
  /** Stores the event for delivery, in `tx` when given. */
  publish: (event: Event, tx?: Tx) => Promise<void>;
  unitOfWork: () => UnitOfWork;
  /** The stored heir while it is still a live, enabled admin of the org, else another one (`pickHeir`). */
  heirOf: (
    orgId: string,
    userId: string,
    stored: string | null,
  ) => Promise<string | null>;
  users: () => Pick<
    UserRepository,
    | 'stampDeletedAt'
    | 'listPurgeDue'
    | 'setPurgeState'
    | 'hardDeleteIfStillDeleted'
  >;
  /** The person's own documents, in order; each can run again. None starts once `signal` has aborted. */
  eraseDocs: (
    user: UserDto,
    deletedAt: Date,
    signal?: AbortSignal,
  ) => Promise<void>;
  hooks: UserPurgeHooks;
}

/** Chats and search history go to their own purge, then activities, the calls made with their tokens, used reset links,
 * sign-ins (refresh-token families), picture and Slack links. */
export async function eraseUserDocs(
  user: UserDto,
  deletedAt: Date,
  signal?: AbortSignal,
): Promise<void> {
  const orgId = user.orgId;
  const userId = user._id;
  // Once the runner gave up on the batch another replica may own the task: no further delete starts.
  const stillOurs = (): void => signal?.throwIfAborted();
  // The admin chose to delete their data: shared projects go to the heir, private ones are deleted.
  if (user.purge?.deleteData && user.purge.heirUserId) {
    stillOurs();
    await settleProjectsForDataDelete(orgId, userId, user.purge.heirUserId);
  }
  stillOurs();
  await getConversationRepository().softDeleteByOwner(
    orgId,
    userId,
    deletedAt.getTime(),
  );
  stillOurs();
  await getSemanticSearchRepository().deleteVisible(orgId, userId, {
    owned: true,
    shared: false,
  });
  stillOurs();
  await getActivityRepository().deleteForUser(orgId, userId);
  stillOurs();
  await eraseAgentCallsForUser(orgId, userId);
  stillOurs();
  await getResetLinkRepository().deleteForUser(orgId, userId);
  stillOurs();
  await getSessionFamilyRepository().deleteForUser(orgId, userId);
  stillOurs();
  await getPictureRepository().remove(orgId, userId);
  stillOurs();
  await getSlackUserLinkRepository().removeForUser(orgId, userId);
}

const defaultDeps = (
  kv: Pick<KeyValueStoreService, 'get' | 'delete'>,
): UserPurgeDeps => ({
  kv,
  orgs: activeOrgIds,
  publish: (event, tx) => appendEntityEvent(event, tx),
  unitOfWork: () => createUnitOfWork(isReplicaSet()),
  heirOf: (orgId, userId, stored) => pickHeir(orgId, userId, stored),
  users: getUserRepository,
  eraseDocs: eraseUserDocs,
  hooks: installed,
});

/** A stored page position `{deletedAt (ms), id}`; null for anything else. */
const pageAfter = (raw: unknown): { deletedAt: Date; id: string } | null => {
  if (raw === null || typeof raw !== 'object') return null;
  const { deletedAt, id } = raw as { deletedAt?: unknown; id?: unknown };
  return typeof deletedAt === 'number' &&
    Number.isFinite(deletedAt) &&
    typeof id === 'string' &&
    id !== ''
    ? { deletedAt: new Date(deletedAt), id }
    : null;
};

const parseResult = (raw: unknown): PurgeResult | null => {
  if (raw === null || raw === undefined || raw === '') return null;
  try {
    const value: unknown = typeof raw === 'string' ? JSON.parse(raw) : raw;
    return value && typeof value === 'object' && 'state' in value
      ? (value as PurgeResult)
      : null;
  } catch {
    return null;
  }
};

/** The grace window: `USER_PURGE_GRACE_SECONDS` (tests) wins over `softDeleteGraceDays`. */
export function userPurgeGraceMs(ctx: JanitorContext): number {
  const override = envSeconds('USER_PURGE_GRACE_SECONDS');
  return override === null
    ? retentionMs(ctx.settings, 'softDeleteGraceDays')
    : override * 1000;
}

const resultWaitMs = (): number =>
  (envSeconds('USER_PURGE_RESULT_WAIT_SECONDS') ?? 2 * 3600) * 1000;

/**
 * `userPurge`: erases removed people once `softDeleteGraceDays` has passed since their removal. For each one
 * it asks the connectors service (`userPurged`) to erase what it holds (their personal connectors, artifacts, keys and
 * the graph user last) and reads its answer from the key-value store; once that is `done` it erases the person's own
 * documents here, the account last, which frees the address. The account goes only while it is still removed at the
 * same time, so a restore always wins. Nobody to take over what they owned (no admin): the person is skipped.
 * Accounts removed before `deletedAt` was stored get it now, so their window starts now. Dry-run by default.
 */
export function createUserPurgeTask(
  kv: Pick<KeyValueStoreService, 'get' | 'delete'>,
  overrides: Partial<UserPurgeDeps> = {},
): JanitorTask {
  const deps = { ...defaultDeps(kv), ...overrides };

  const purgeEvent = (
    user: UserDto,
    deletedAt: Date,
    heirUserId: string,
    dryRun: boolean,
    connectorDeletes?: string[],
  ): Event => ({
    eventType: EventType.PurgeUserEvent,
    timestamp: Date.now(),
    payload: {
      orgId: user.orgId,
      userId: user._id,
      email: user.email,
      heirUserId,
      deletedAt: deletedAt.getTime(),
      dryRun,
      ...(connectorDeletes?.length ? { connectorDeletes } : {}),
      ...(user.purge?.deleteData ? { deleteData: true } : {}),
    },
  });

  /**
   * Stores the request and its event in one commit: a successor reads a request as sent only when its event was
   * stored with it. False when the account is no longer removed at `deletedAt` (nothing is stored then).
   */
  const request = (
    user: UserDto,
    deletedAt: Date,
    state: UserPurgeState,
    event: Event,
  ): Promise<boolean> =>
    deps.unitOfWork().run(async (tx) => {
      if (
        !(await deps
          .users()
          .setPurgeState(user.orgId, user._id, deletedAt, state, tx))
      )
        return false;
      await deps.publish(event, tx);
      return true;
    });

  /**
   * The eligibility hook, asked with the batch's signal. A check still running when the runner gives up is charged to
   * the person at once, before the runner saves the batch's attempts: a hook that keeps outrunning the deadline runs
   * out of attempts for that person instead of holding back the rest of the organisation.
   */
  const eligible = (
    ctx: JanitorContext,
    user: UserDto,
    item: string,
  ): Promise<boolean> => {
    const signal = ctx.signal;
    if (signal === undefined) return Promise.resolve(deps.hooks.eligible(user));
    signal.throwIfAborted();
    return new Promise<boolean>((resolve, reject) => {
      const onAbort = (): void => {
        ctx.attempts.fail(item);
        reject(
          signal.reason instanceof Error
            ? signal.reason
            : new Error('the batch was stopped'),
        );
      };
      signal.addEventListener('abort', onAbort, { once: true });
      Promise.resolve()
        .then(() => deps.hooks.eligible(user, signal))
        .then(resolve, reject)
        .finally(() => {
          signal.removeEventListener('abort', onAbort);
        });
    });
  };

  /** One person's next step; returns what it counts as. */
  const advance = async (
    ctx: JanitorContext,
    user: UserDto,
  ): Promise<'deleted' | 'skipped' | 'waiting'> => {
    // Once the runner gave up on the batch another replica may own the task: no write after that.
    const stillOurs = (): void => ctx.signal?.throwIfAborted();
    const orgId = user.orgId;
    const userId = user._id;
    const deletedAt = new Date(user.deletedAt as Date);
    const key = purgeResultKey(orgId, userId);
    const result = parseResult(await deps.kv.get<unknown>(key));
    const purge: UserPurgeState = user.purge ?? {};
    const now = ctx.now.getTime();
    stillOurs();

    if (purge.requestedAt === undefined) {
      if (result?.state === 'dryRun') {
        ctx.logger.info('user purge (dry run)', {
          orgId,
          userId,
          counts: result.counts ?? {},
        });
        await deps.kv.delete(key);
        return 'deleted';
      }
      if (result) await deps.kv.delete(key);
      const heir = await deps.heirOf(orgId, userId, purge.heirUserId ?? null);
      if (!heir) {
        ctx.logger.warn('user purge skipped: noHeir', { orgId, userId });
        return 'skipped';
      }
      stillOurs();
      const event = purgeEvent(user, deletedAt, heir, ctx.task.dryRun);
      if (ctx.task.dryRun) {
        await deps.publish(event);
        return 'waiting';
      }
      const requested = await request(
        user,
        deletedAt,
        {
          ...purge,
          heirUserId: heir,
          requestedAt: now,
          attempts: (purge.attempts ?? 0) + 1,
        },
        event,
      );
      return requested ? 'waiting' : 'skipped';
    }

    if (result?.state === 'done') {
      if (ctx.task.dryRun) return 'waiting';
      await deps.eraseDocs(user, deletedAt, ctx.signal);
      stillOurs();
      await deps.hooks.deleteCredential(user);
      stillOurs();
      if (
        await deps.users().hardDeleteIfStillDeleted(orgId, userId, deletedAt)
      ) {
        await deps.hooks.afterPurge(user);
        ctx.logger.info('user purged', {
          orgId,
          userId,
          counts: result.counts ?? {},
        });
      }
      stillOurs();
      await deps.kv.delete(key);
      return 'deleted';
    }

    if (result?.state === 'refused') {
      ctx.logger.warn('user purge refused: the graph user is active again', {
        orgId,
        userId,
      });
      if (!ctx.task.dryRun)
        await deps.users().setPurgeState(orgId, userId, deletedAt, null);
      stillOurs();
      await deps.kv.delete(key);
      return 'skipped';
    }

    const attempts = purge.attempts ?? 0;
    // A failure is asked again at once, a missing or `busy` answer after the wait; a purge that keeps failing once a day.
    const gap =
      attempts >= MAX_FAST_ATTEMPTS
        ? DAY_MS
        : result?.state === 'failed'
          ? 0
          : resultWaitMs();
    if (now - purge.requestedAt < gap) return 'waiting';
    if (ctx.task.dryRun) return 'waiting';
    if (attempts >= MAX_FAST_ATTEMPTS)
      ctx.logger.error('user purge keeps failing', {
        orgId,
        userId,
        attempts,
        lastError: result?.error ?? purge.lastError,
      });
    const heir = await deps.heirOf(orgId, userId, purge.heirUserId ?? null);
    if (!heir) return 'skipped';
    stillOurs();
    const requested = await request(
      user,
      deletedAt,
      {
        ...purge,
        heirUserId: heir,
        requestedAt: now,
        attempts: attempts + 1,
        ...(result?.error ? { lastError: result.error } : {}),
      },
      purgeEvent(
        user,
        deletedAt,
        heir,
        false,
        Array.isArray(result?.deleting)
          ? result.deleting.map(String)
          : undefined,
      ),
    );
    // The answer goes only once the request that carries its connectors has committed: a batch stopped before that
    // leaves it for the next one to send again.
    if (requested && result) {
      stillOurs();
      await deps.kv.delete(key);
    }
    return 'waiting';
  };

  return {
    name: NAME,
    intervalMs: 15 * 60_000,
    leased: true,
    defaultEnabled: true,
    defaultDryRun: true,
    settingKeys: ['softDeleteGraceDays'],
    // The org list is read as the jobs role on PostgreSQL.
    available: () => docStore() !== 'postgres' || !!process.env.PG_JOBS_URL,
    async runBatch(ctx): Promise<JanitorBatchResult> {
      const result: JanitorBatchResult = {
        processed: 0,
        deleted: 0,
        skipped: 0,
        failed: 0,
        more: false,
      };
      // `{org, after}`: the next page of that organisation, past the people a full page already took (stuck ones
      // included), so a page of purges that keep failing or waiting never holds back the rest; `{org}`: that one is done.
      const stored = ctx.cursor;
      const resume =
        typeof stored.org === 'string' ? pageAfter(stored.after) : null;
      const orgId = resume
        ? (stored.org as string)
        : (await deps.orgs())
            .sort()
            .find(
              (id) => id > (typeof stored.org === 'string' ? stored.org : ''),
            );
      if (!orgId) {
        result.cursor = {};
        return result;
      }
      const cutoff = new Date(ctx.now.getTime() - userPurgeGraceMs(ctx));
      const page: { full: boolean; last?: UserDto } = { full: false };
      await forEnumeratedOrg(orgId, `janitor.${NAME}`, async () => {
        if (!ctx.task.dryRun && !resume) {
          ctx.signal?.throwIfAborted();
          await deps.users().stampDeletedAt(orgId, ctx.now, STAMP_BATCH);
        }
        const due = await deps
          .users()
          .listPurgeDue(orgId, cutoff, BATCH, resume ?? undefined);
        page.full = due.length >= BATCH;
        page.last = due[due.length - 1];
        for (const user of due) {
          if (ctx.signal?.aborted) break;
          result.processed += 1;
          const item = `user:${user._id}`;
          if (ctx.attempts.blocked(item)) {
            result.skipped += 1;
            continue;
          }
          try {
            // A hook that failed to answer is a failure of this person's step, not a "no": counted, and the page goes on.
            if (!(await eligible(ctx, user, item))) {
              result.skipped += 1;
              continue;
            }
            const outcome = await advance(ctx, user);
            if (outcome === 'deleted') result.deleted += 1;
            if (outcome === 'skipped') result.skipped += 1;
          } catch (error) {
            if (ctx.signal?.aborted) break;
            result.failed += 1;
            ctx.attempts.fail(item);
            ctx.logger.error('user purge step failed', {
              orgId,
              userId: user._id,
              errorType: error instanceof Error ? error.name : typeof error,
            });
          }
        }
      });
      result.more = true;
      result.cursor =
        page.full && page.last?.deletedAt
          ? {
              org: orgId,
              after: {
                deletedAt: new Date(page.last.deletedAt).getTime(),
                id: page.last._id,
              },
            }
          : { org: orgId };
      return result;
    },
  };
}
