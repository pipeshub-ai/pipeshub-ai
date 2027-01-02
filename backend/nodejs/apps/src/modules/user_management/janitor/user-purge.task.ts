import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { eraseAgentCallsForUser } from '../../../libs/middlewares/agent-call-hooks';
import { envSeconds, retentionMs } from '../../../libs/janitor/data-retention';
import { getActivityRepository } from '../../../libs/repositories/activity';
import { activeOrgIds } from '../../../libs/repositories/agent-harness/active-orgs';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { getCredentialRepository } from '../../../libs/repositories/credential';
import { getDashboardRepository } from '../../../libs/repositories/dashboard';
import { getItemPinRepository } from '../../../libs/repositories/item-pin';
import { getOAuthTokenRepository } from '../../../libs/repositories/oauth-token';
import { getPictureRepository } from '../../../libs/repositories/picture';
import { getResetLinkRepository } from '../../../libs/repositories/reset-link';
import { getSemanticSearchRepository } from '../../../libs/repositories/semantic-search';
import { getSessionFamilyRepository } from '../../../libs/repositories/session-family';
import { getSlackUserLinkRepository } from '../../../libs/repositories/slack-user-link';
import {
  createUnitOfWork,
  unitsAreAtomic,
} from '../../../libs/repositories/doc-store';
import { docStore } from '../../../libs/repositories/store-select';
import type { Tx, UnitOfWork } from '../../../libs/repositories/uow';
import {
  getUserRepository,
  type UserDto,
  type UserPurgeState,
  type UserRepository,
} from '../../../libs/repositories/user';
import { parseStored } from '../../../libs/services/janitor/state';
import type {
  JanitorBatchResult,
  JanitorContext,
  JanitorTask,
} from '../../../libs/services/janitor/types';
import { changingAccounts } from '../services/older-changes.service';
import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { isReplicaSet } from '../../../libs/utils/replica-set';
import {
  appendEntityEvent,
  EventType,
  type Event,
  type ProjectCollection,
} from '../services/entity_events.service';
import { passOnConversations } from '../services/principal-deletion.service';
import {
  pickHeir,
  projectCollections,
  handOverDashboardStep,
  readByTheLiving,
  settleProjectsForDataDelete,
} from '../services/user-lifecycle.service';

const NAME = 'userPurge';
const BATCH = 50;
const STAMP_BATCH = 500;
const DAY_MS = 24 * 3600_000;
/** After this many requests a failing purge is asked again only once a day. */
const MAX_FAST_ATTEMPTS = 10;

/** An erasure that started and whose first request is not stored yet: it is due at once, and has no answer. */
const NOT_SENT = { requestedAt: 0 } as const;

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
  /** The `requestedAt` of the request it answers; absent from an answer written before the service echoed it. */
  requestedAt?: number;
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
  appendEvent: (event: Event, tx?: Tx) => Promise<void>;
  unitOfWork: () => UnitOfWork;
  /** Whether a unit of work commits all its writes or none (false on a standalone MongoDB). */
  atomicUnits: () => boolean;
  /** The stored heir while it is still a live, enabled admin of the org, else another one (`pickHeir`). */
  heirOf: (
    orgId: string,
    userId: string,
    stored: string | null,
  ) => Promise<string | null>;
  /** Collections of the projects that were handed over (`projectCollections`), for the event. */
  projectCollections: (
    user: UserDto,
  ) => Promise<{ projectCollections?: ProjectCollection[] }>;
  users: () => Pick<
    UserRepository,
    | 'stampDeletedAt'
    | 'listPurgeDue'
    | 'getAny'
    | 'holdRemoved'
    | 'setPurgeState'
    | 'hardDeleteIfStillDeleted'
  >;
  /** The person's own documents, in order; each can run again. None starts once `signal` has aborted. */
  eraseDocs: (
    user: UserDto,
    deletedAt: Date,
    signal?: AbortSignal,
  ) => Promise<void>;
  /**
   * Hands over the person's chats that others can open, where the removal did not, and names the live ones that outlive
   * them: someone else's now (up to `limit`) or left as they are. Can run again.
   */
  settleChats: (
    orgId: string,
    userId: string,
    limit: number,
  ) => Promise<string[]>;
  /** Whether an older release changed the account and nobody has looked at it yet: erasing would remove what shows it. */
  changing: (orgId: string, userId: string) => Promise<boolean>;
  hooks: UserPurgeHooks;
}

/** More chats than this are not named in an event: without the list the made files of every chat stay. */
export const PASSED_ON_CHATS_MAX = 20_000;

/** The person's chats nobody else can open go to their own purge. Again a hand-over first, for a request sent before it. */
export async function eraseOwnChats(
  orgId: string,
  userId: string,
  deletedAt: Date,
): Promise<void> {
  const left = await passOnConversations(orgId, userId);
  await getConversationRepository().softDeleteByOwner(
    orgId,
    userId,
    deletedAt.getTime(),
    left,
  );
}

/**
 * Hands on the dashboards the person still has: a removal that stopped left them, one that found nobody to take them, or, on a
 * MongoDB without transactions, a restore of an earlier removal that came late. Such a restore finds them only by the person's
 * entry in each. So the person is taken out of all of them and then looked for once more, until a look finds nothing to hand on:
 * from then on none can come back to them, whatever still runs, and what they have left is private and goes with them.
 */
async function passOnDashboards(
  { orgId, _id: userId, purge }: UserDto,
  signal?: AbortSignal,
): Promise<void> {
  const dashboards = getDashboardRepository();
  for (let first = true; ; first = false) {
    signal?.throwIfAborted();
    const { total } = await dashboards.list(
      { orgId, userId },
      { skip: 0, limit: 1 },
    );
    let moved = 0;
    if (total > 0) {
      // The request that named an heir can be a day old.
      const heir = await pickHeir(orgId, userId, purge?.heirUserId ?? null);
      if (!heir)
        throw new Error('No admin is there to take the dashboards over');
      const which = purge?.deleteData
        ? await readByTheLiving(orgId, userId)
        : 'all';
      let step: number;
      do {
        signal?.throwIfAborted();
        step = await handOverDashboardStep(orgId, userId, heir, which);
        moved += step;
      } while (step > 0);
    }
    if (moved === 0 && !first) return;
    signal?.throwIfAborted();
    await dashboards.forgetPerson(orgId, userId, signal);
  }
}

/** Dashboards go to the heir (only the shared ones when their data is to be deleted), and the person's id leaves those of others;
 * their pins go.
 * Chats and search history go to their own purge (but for chats a project's people still open), then activities, the calls
 * made with their tokens, used reset links, their revoked access tokens, sign-ins (refresh-token families), picture and Slack links. */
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
    // Before the private projects go with every chat still in them.
    await passOnConversations(orgId, userId);
    stillOurs();
    await settleProjectsForDataDelete(
      orgId,
      userId,
      user.purge.heirUserId,
      signal,
    );
  }
  stillOurs();
  await passOnDashboards(user, signal);
  stillOurs();
  await getDashboardRepository().erasePerson(orgId, userId, signal);
  stillOurs();
  await getItemPinRepository().erasePerson(orgId, userId);
  stillOurs();
  await eraseOwnChats(orgId, userId, deletedAt);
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
  await getOAuthTokenRepository().deleteRevokedAccessForUser(orgId, userId);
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
  appendEvent: (event, tx) => appendEntityEvent(event, tx),
  unitOfWork: () => createUnitOfWork(isReplicaSet()),
  atomicUnits: () => unitsAreAtomic(isReplicaSet()),
  heirOf: (orgId, userId, stored) => pickHeir(orgId, userId, stored),
  projectCollections: async (user) => {
    const { orgId, _id, purge } = user;
    const all = await projectCollections(orgId, purge);
    // Nothing waits for the person any more: what is still theirs goes to the heir.
    const others = all.projectCollections?.filter((c) => c.ownerUserId !== _id);
    return others?.length ? { projectCollections: others } : {};
  },
  users: getUserRepository,
  eraseDocs: eraseUserDocs,
  settleChats: async (orgId, userId, limit) => [
    ...(await passOnConversations(orgId, userId)),
    ...(await getConversationRepository().listTakenFrom(orgId, userId, limit)),
  ],
  changing: async (orgId, userId) =>
    (await changingAccounts(orgId)).has(userId),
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
    const value = parseStored(raw); // the connectors service has stored it encoded twice too
    if (!value || typeof value !== 'object' || !('state' in value)) return null;
    // Answers stored twice could not be read before, so one that names no request can be older than the request that
    // waits now. It counts as missing and the purge is asked for again. A preview erases nothing: it stays readable.
    const twice =
      typeof raw === 'string' && typeof JSON.parse(raw) === 'string';
    if (twice && !('requestedAt' in value) && value.state !== 'dryRun')
      return null;
    return value as PurgeResult;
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

  /** The page was read once, for many people: someone restored since keeps their chats. */
  const stillRemoved = async (
    user: UserDto,
    deletedAt: Date,
  ): Promise<boolean> => {
    const now = await deps.users().getAny(user.orgId, user._id);
    return (
      now?.isDeleted === true &&
      now.deletedAt !== undefined &&
      new Date(now.deletedAt).getTime() === deletedAt.getTime()
    );
  };

  /** Null, with nothing changed, once the account is no longer removed at `deletedAt`. */
  const purgeEvent = async (
    user: UserDto,
    deletedAt: Date,
    heirUserId: string,
    dryRun: boolean,
    requestedAt: number,
    connectorDeletes?: string[],
  ): Promise<Event | null> => {
    if (!dryRun && !(await stillRemoved(user, deletedAt))) return null;
    const passedOnChats = dryRun
      ? undefined
      : await deps.settleChats(user.orgId, user._id, PASSED_ON_CHATS_MAX + 1);
    return {
      eventType: EventType.PurgeUserEvent,
      timestamp: Date.now(),
      payload: {
        orgId: user.orgId,
        userId: user._id,
        email: user.email,
        heirUserId,
        ...(await deps.projectCollections(user)),
        deletedAt: deletedAt.getTime(),
        dryRun,
        requestedAt,
        ...(connectorDeletes?.length ? { connectorDeletes } : {}),
        ...(passedOnChats && passedOnChats.length <= PASSED_ON_CHATS_MAX
          ? { passedOnChats }
          : {}),
        ...(user.purge?.deleteData ? { deleteData: true } : {}),
      },
    };
  };

  /**
   * Stores the request and its event in one commit: a successor reads a request as sent only when its event was
   * stored with it. False when the account is no longer removed at `deletedAt` (nothing is stored then). Where a unit
   * cannot roll back (a standalone MongoDB), a request whose event failed to store is undone, only while it is still
   * the stored one: otherwise the person would wait out a request that was never sent, and be charged an attempt for it.
   */
  const request = async (
    ctx: JanitorContext,
    user: UserDto,
    deletedAt: Date,
    state: UserPurgeState & { requestedAt: number },
    event: Event,
  ): Promise<boolean> => {
    // Set inside the unit, which TypeScript does not follow into the catch below.
    const unit = { stored: false };
    try {
      return await deps.unitOfWork().run(async (tx) => {
        // The store can start the unit, or start it again, after the runner gave up on the batch.
        ctx.signal?.throwIfAborted();
        unit.stored = false;
        if (
          !(await deps
            .users()
            .setPurgeState(user.orgId, user._id, deletedAt, state, tx))
        )
          return false;
        unit.stored = true;
        await deps.appendEvent(event, tx);
        return true;
      });
    } catch (error) {
      if (unit.stored && !deps.atomicUnits())
        await deps
          .users()
          .setPurgeState(
            user.orgId,
            user._id,
            deletedAt,
            user.purge ?? null,
            undefined,
            { whileRequestedAt: state.requestedAt },
          )
          .catch((undo: unknown) => {
            ctx.logger.warn('user purge request not undone', {
              orgId: user.orgId,
              userId: user._id,
              errorType: undo instanceof Error ? undo.name : typeof undo,
            });
          });
      throw error;
    }
  };

  /**
   * One person's step. A step still running when the runner gives up is charged to the person at once, before the
   * runner saves the batch's attempts: the next batch starts again at that person, so a person whose step keeps
   * outrunning the deadline (a slow eligibility hook, an erase that never fits the budget) runs out of attempts and is
   * passed over instead of holding back the rest of the organisation.
   */
  const charged = async <T>(
    ctx: JanitorContext,
    item: string,
    step: () => Promise<T>,
  ): Promise<T> => {
    const signal = ctx.signal;
    if (signal === undefined) return step();
    signal.throwIfAborted();
    const onAbort = (): void => ctx.attempts.fail(item);
    signal.addEventListener('abort', onAbort, { once: true });
    try {
      return await step();
    } finally {
      signal.removeEventListener('abort', onAbort);
    }
  };

  /** The eligibility hook, asked with the batch's signal; it stops waiting for a hook once the runner gives up. */
  const eligible = (ctx: JanitorContext, user: UserDto): Promise<boolean> => {
    const signal = ctx.signal;
    if (signal === undefined) return Promise.resolve(deps.hooks.eligible(user));
    signal.throwIfAborted();
    return new Promise<boolean>((resolve, reject) => {
      const onAbort = (): void => {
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

  /**
   * Marks the erasure as started on the state as it is stored now, not on the page's: a delete that was repeated since
   * the page was read may have added projects to it. Returns that state; null, with nothing written, when the account is
   * no longer removed at `deletedAt`, was asked for meanwhile, or has another heir by now: the next run reads it anew.
   */
  const start = (
    ctx: JanitorContext,
    { orgId, _id: userId, purge }: UserDto,
    deletedAt: Date,
  ): Promise<UserPurgeState | null> =>
    deps.unitOfWork().run(async (tx) => {
      ctx.signal?.throwIfAborted();
      const users = deps.users();
      const stored = await users.holdRemoved(orgId, userId, deletedAt, tx);
      if (
        !stored ||
        stored.requestedAt !== undefined ||
        stored.heirUserId !== purge?.heirUserId
      )
        return null;
      const next = { ...stored, ...NOT_SENT };
      return (await users.setPurgeState(orgId, userId, deletedAt, next, tx))
        ? stored
        : null;
    });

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
      // A preview left from dry-run mode answers no live run: it is dropped below and the purge requested.
      if (result?.state === 'dryRun' && ctx.task.dryRun) {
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
      // Stored before a chat of theirs changes hands: from here on a restore is refused, as one that found their chats
      // with someone else could not give them back. When this stops before the request, the next run goes on from here.
      const stored = ctx.task.dryRun
        ? purge
        : await start(ctx, user, deletedAt);
      if (!stored) return 'skipped';
      const started = { ...user, purge: { ...stored, ...NOT_SENT } };
      const event = await purgeEvent(
        started,
        deletedAt,
        heir,
        ctx.task.dryRun,
        now,
      );
      if (!event) return 'skipped';
      if (ctx.task.dryRun) {
        await deps.appendEvent(event);
        return 'waiting';
      }
      const requested = await request(
        ctx,
        started,
        deletedAt,
        {
          ...stored,
          heirUserId: heir,
          requestedAt: now,
          attempts: (stored.attempts ?? 0) + 1,
        },
        event,
      );
      return requested ? 'waiting' : 'skipped';
    }

    // Every request of the person answers at the same key: an answer to an earlier request is no answer to this one.
    // An answer that does not name its request counts until a request is sent after it.
    const answer =
      result &&
      purge.requestedAt !== NOT_SENT.requestedAt &&
      (result.requestedAt === undefined
        ? (result.at ?? 0) !== purge.retriedAnswerAt
        : result.requestedAt === purge.requestedAt)
        ? result
        : null;

    if (answer?.state === 'done') {
      if (ctx.task.dryRun) return 'waiting';
      if (await deps.changing(orgId, userId)) return 'waiting';
      stillOurs();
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
          counts: answer.counts ?? {},
        });
      }
      stillOurs();
      await deps.kv.delete(key);
      return 'deleted';
    }

    if (answer?.state === 'refused') {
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
        : answer?.state === 'failed'
          ? 0
          : resultWaitMs();
    if (now - purge.requestedAt < gap) return 'waiting';
    if (ctx.task.dryRun) return 'waiting';
    if (attempts >= MAX_FAST_ATTEMPTS)
      ctx.logger.error('user purge keeps failing', {
        orgId,
        userId,
        attempts,
        lastError: answer?.error ?? purge.lastError,
      });
    const heir = await deps.heirOf(orgId, userId, purge.heirUserId ?? null);
    if (!heir) return 'skipped';
    stillOurs();
    // The answer stays where it is: the next request's answer replaces it, and until then it answers an earlier
    // request. Deleting it could remove an answer to this request that arrived meanwhile, or, before this request
    // commits, the connectors it hands back.
    // An answer that names no request is marked as retried, so it is not read as the answer to the next one too.
    const retried =
      answer && answer.requestedAt === undefined
        ? { retriedAnswerAt: answer.at ?? 0 }
        : {};
    const event = await purgeEvent(
      user,
      deletedAt,
      heir,
      false,
      now,
      // From the stored answer even when it answers an earlier request: the connectors it sent to deletion were sent
      // all the same, and without them a delete that failed reads as one still running.
      Array.isArray(result?.deleting) ? result.deleting.map(String) : undefined,
    );
    if (!event) return 'skipped';
    const requested = await request(
      ctx,
      user,
      deletedAt,
      {
        ...purge,
        heirUserId: heir,
        requestedAt: now,
        attempts: attempts + 1,
        ...(answer?.error ? { lastError: answer.error } : {}),
        ...retried,
      },
      event,
    );
    return requested ? 'waiting' : 'skipped';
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
            const outcome = await charged(ctx, item, async () =>
              // A hook that failed to answer is a failure of this person's step, not a "no": counted, and the page goes on.
              (await eligible(ctx, user)) ? advance(ctx, user) : 'skipped',
            );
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
