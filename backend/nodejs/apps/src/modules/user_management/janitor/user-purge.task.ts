import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { envSeconds, retentionMs } from '../../../libs/janitor/data-retention';
import { getActivityRepository } from '../../../libs/repositories/activity';
import { activeOrgIds } from '../../../libs/repositories/agent-harness/active-orgs';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { getCredentialRepository } from '../../../libs/repositories/credential';
import { getPictureRepository } from '../../../libs/repositories/picture';
import { getSemanticSearchRepository } from '../../../libs/repositories/semantic-search';
import { getSlackUserLinkRepository } from '../../../libs/repositories/slack-user-link';
import { docStore } from '../../../libs/repositories/store-select';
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
import {
  appendEntityEvent,
  EventType,
  type Event,
  type UserPurgedEvent,
} from '../services/entity_events.service';
import { pickHeir } from '../services/user-lifecycle.service';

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
}

/** What an edition changes about erasing a person; the default is the shared behaviour. */
export interface UserPurgeHooks {
  /** False keeps the account (it is not erased this run). */
  eligible(user: UserDto): boolean;
  deleteCredential(user: UserDto): Promise<void>;
  afterPurge(user: UserDto): Promise<void>;
}

export const defaultUserPurgeHooks: UserPurgeHooks = {
  eligible: () => true,
  deleteCredential: (user) =>
    getCredentialRepository().deleteForUser(String(user._id), user.email),
  afterPurge: async () => undefined,
};

export interface UserPurgeDeps {
  kv: Pick<KeyValueStoreService, 'get' | 'delete'>;
  orgs: () => Promise<string[]>;
  publish: (event: Event) => Promise<void>;
  heirOf: (orgId: string, userId: string) => Promise<string | null>;
  users: () => Pick<
    UserRepository,
    'stampDeletedAt' | 'listPurgeDue' | 'setPurgeState' | 'hardDeleteIfStillDeleted'
  >;
  /** The person's own documents, in order; each can run again. */
  eraseDocs: (user: UserDto, deletedAt: Date) => Promise<void>;
  hooks: UserPurgeHooks;
}

/** Chats and search history go to their own purge, then activities, picture, credential and Slack links. */
async function eraseUserDocs(user: UserDto, deletedAt: Date): Promise<void> {
  const orgId = String(user.orgId);
  const userId = String(user._id);
  await getConversationRepository().softDeleteByOwner(
    orgId,
    userId,
    deletedAt.getTime(),
  );
  await getSemanticSearchRepository().deleteVisible(orgId, userId, {
    owned: true,
    shared: false,
  });
  await getActivityRepository().deleteForUser(orgId, userId);
  await getPictureRepository().remove(orgId, userId);
  await getSlackUserLinkRepository().removeForUser(orgId, userId);
}

const defaultDeps = (
  kv: Pick<KeyValueStoreService, 'get' | 'delete'>,
): UserPurgeDeps => ({
  kv,
  orgs: activeOrgIds,
  publish: (event) => appendEntityEvent(event),
  heirOf: (orgId, userId) => pickHeir(orgId, userId, null),
  users: getUserRepository,
  eraseDocs: eraseUserDocs,
  hooks: defaultUserPurgeHooks,
});

const parseResult = (raw: unknown): PurgeResult | null => {
  if (raw === null || raw === undefined || raw === '') return null;
  try {
    const value = typeof raw === 'string' ? JSON.parse(raw) : raw;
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
 * `userPurge` (C9, C12): erases removed people once `softDeleteGraceDays` has passed since their removal. For each one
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

  const publish = (
    user: UserDto,
    deletedAt: Date,
    heirUserId: string,
    dryRun: boolean,
  ): Promise<void> =>
    deps.publish({
      eventType: EventType.PurgeUserEvent,
      timestamp: Date.now(),
      payload: {
        orgId: String(user.orgId),
        userId: String(user._id),
        email: user.email,
        heirUserId,
        deletedAt: deletedAt.getTime(),
        dryRun,
      } as UserPurgedEvent,
    });

  /** One person's next step; returns what it counts as. */
  const advance = async (
    ctx: JanitorContext,
    user: UserDto,
  ): Promise<'deleted' | 'skipped' | 'waiting'> => {
    const orgId = String(user.orgId);
    const userId = String(user._id);
    const deletedAt = new Date(user.deletedAt as Date);
    const key = purgeResultKey(orgId, userId);
    const result = parseResult(await deps.kv.get<unknown>(key));
    const purge: UserPurgeState = user.purge ?? {};
    const now = ctx.now.getTime();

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
      const heir = purge.heirUserId ?? (await deps.heirOf(orgId, userId));
      if (!heir) {
        ctx.logger.warn('user purge skipped: noHeir', { orgId, userId });
        return 'skipped';
      }
      if (!ctx.task.dryRun) {
        const requested = await deps.users().setPurgeState(orgId, userId, deletedAt, {
          ...purge,
          heirUserId: heir,
          requestedAt: now,
          attempts: (purge.attempts ?? 0) + 1,
        });
        if (!requested) return 'skipped';
      }
      await publish(user, deletedAt, heir, ctx.task.dryRun);
      return 'waiting';
    }

    if (result?.state === 'done') {
      if (ctx.task.dryRun) return 'waiting';
      await deps.eraseDocs(user, deletedAt);
      await deps.hooks.deleteCredential(user);
      if (await deps.users().hardDeleteIfStillDeleted(orgId, userId, deletedAt)) {
        await deps.hooks.afterPurge(user);
        ctx.logger.info('user purged', { orgId, userId, counts: result.counts ?? {} });
      }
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
    if (result) await deps.kv.delete(key);
    const heir = purge.heirUserId ?? (await deps.heirOf(orgId, userId));
    if (!heir) return 'skipped';
    const requested = await deps.users().setPurgeState(orgId, userId, deletedAt, {
      ...purge,
      heirUserId: heir,
      requestedAt: now,
      attempts: attempts + 1,
      ...(result?.error ? { lastError: result.error } : {}),
    });
    if (requested) await publish(user, deletedAt, heir, false);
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
      const after = typeof ctx.cursor.org === 'string' ? ctx.cursor.org : '';
      const orgId = (await deps.orgs()).sort().find((id) => id > after);
      if (!orgId) {
        result.cursor = {};
        return result;
      }
      const cutoff = new Date(ctx.now.getTime() - userPurgeGraceMs(ctx));
      await forEnumeratedOrg(orgId, `janitor.${NAME}`, async () => {
        if (!ctx.task.dryRun)
          await deps.users().stampDeletedAt(orgId, ctx.now, STAMP_BATCH);
        const due = await deps.users().listPurgeDue(orgId, cutoff, BATCH);
        for (const user of due) {
          result.processed += 1;
          const item = `user:${String(user._id)}`;
          if (!deps.hooks.eligible(user) || ctx.attempts.blocked(item)) {
            result.skipped += 1;
            continue;
          }
          try {
            const outcome = await advance(ctx, user);
            if (outcome === 'deleted') result.deleted += 1;
            if (outcome === 'skipped') result.skipped += 1;
          } catch (error) {
            result.failed += 1;
            ctx.attempts.fail(item);
            ctx.logger.error('user purge step failed', {
              orgId,
              userId: String(user._id),
              errorType: error instanceof Error ? error.name : typeof error,
            });
          }
        }
      });
      result.more = true;
      result.cursor = { org: orgId };
      return result;
    },
  };
}

