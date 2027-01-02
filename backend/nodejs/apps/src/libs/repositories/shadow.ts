/**
 * Shadow reads (`DOC_STORE=shadow`): MongoDB stays the store the application reads and writes. A sampled read is also run on the
 * PostgreSQL implementation, after the answer has been returned, and the two answers are compared. The answer to the caller never
 * depends on PostgreSQL: the shadow read is not awaited, runs in a read-only unit of work, is bounded by a timeout and by the number
 * in flight, and any failure of it is only counted. A difference is logged with ids and field paths, never with content, and is
 * counted per repository (`docstore_shadow_reads_total{repo,result}`).
 *
 * A difference is re-checked once after a settle delay (the copy lags the application by a moment); only a difference that is still
 * there is reported. Reads that are given a transaction are not compared when that transaction is open (they see writes PostgreSQL
 * has not got), and a call that is not a read by name is passed through untouched.
 */
import { Logger } from '../services/logger.service';
import { jsonDiff } from './json-compare';
import type { AddressHolder } from './user/push-hold';
import { emitPlatformEvent } from '../platform-events';

export const shadowEnabled = (): boolean =>
  (process.env.DOC_STORE ?? '').trim().toLowerCase() === 'shadow';

/**
 * Every list in a JSON answer in one order: objects by `_id`, values by themselves. For the group reads, whose types promise no
 * order for the groups or their members, so an order that differs between the stores is not reported as a difference.
 */
function unordered(v: unknown): unknown {
  const key = (x: unknown): string =>
    String(x !== null && typeof x === 'object' && '_id' in x ? x._id : x);
  const walk = (x: unknown): unknown =>
    Array.isArray(x)
      ? x
          .map(walk)
          .sort((a, b) => (key(a) < key(b) ? -1 : key(a) > key(b) ? 1 : 0))
      : x !== null && typeof x === 'object'
        ? Object.fromEntries(Object.entries(x).map(([k, y]) => [k, walk(y)]))
        : x;
  return v === undefined ? v : walk(JSON.parse(JSON.stringify(v)));
}

/**
 * The repository methods that only read, listed by name (a name prefix is not enough: `issueAccess` starts with "is" and writes).
 * A call not in the list is passed through untouched, so a new read method is shadowed only once it is added here; the shadow
 * test fails for a method of a repository interface that looks like a read and is missing.
 */
export const READ_METHODS: ReadonlySet<string> = new Set([
  'count',
  'countActiveAdmins',
  'countLive',
  'countByProject',
  'countFor',
  'countForOrg',
  'countLive',
  'countLiveAccessForUser',
  'countMessages',
  'countSince',
  'countUsersByOrg',
  'counts',
  'exists',
  'existsLiveEmail',
  'find',
  'findAccessByHash',
  'findActiveByEmail',
  'findAgentRegistrationByAttemptHash',
  'findAgentRegistrationByClaimHash',
  'findAgentRegistrationById',
  'findAgentWithAccess',
  'findAnswers',
  'findArchivable',
  'findAttachmentCarriers',
  'findByClientId',
  'findById',
  'findCitations',
  'findCode',
  'findDeletable',
  'findDeviceByHash',
  'findDeviceByUserCode',
  'findExistingIds',
  'findForFeedback',
  'findForShare',
  'findForTurn',
  'findForUnshare',
  'findGranted',
  'findHarnessSession',
  'findHolders',
  'findInOrg',
  'findLatestQuestionBefore',
  'findIdsByContent',
  'findLive',
  'findLiveAllowedScopes',
  'findLiveByClientId',
  'findLiveIdentity',
  'findMessage',
  'findOpen',
  'findOpenable',
  'findOpenableSummaries',
  'listShared',
  'findOpeningMessage',
  'findOwned',
  'findOwnedByInitiator',
  'findRefreshByHash',
  'findVersion',
  'findVisible',
  'findVisibleSummary',
  'get',
  'getAccountState',
  'getAccountType',
  'getAny',
  'getAnyById',
  'getAuthSnapshot',
  'getByEmail',
  'getByIdOrEmail',
  'getCitations',
  'getContact',
  'getConversationId',
  'getDeleted',
  'getEmail',
  'getFirstLive',
  'getForApprover',
  'getForEdit',
  'getWithFingerprintState',
  'getLive',
  'getLiveByEmail',
  'getLiveById',
  'getLiveFields',
  'getLogo',
  'getNames',
  'getOldestId',
  'getOnboardingStatus',
  'getRoleSnapshot',
  'getServiceAccount',
  'groupsOfUser',
  'findContentCandidates',
  'findDetail',
  'hasGrantRowsSince',
  'hasRemovedAccount',
  'history',
  'readersOf',
  'isAllowed',
  'list',
  'listAccessToCheck',
  'listAccessibleIds',
  'listAdminIds',
  'listAgentRegistrationsForUser',
  'listAgentSharedWithMe',
  'listAllLive',
  'listIdsInOrg',
  'listUserEmails',
  'countOrgDocs',
  'listEraseDue',
  'listUndeactivated',
  'getProgress',
  'getVerifications',
  'listVerifications',
  'pageOlderThan',
  'newestLiveIds',
  'lastActive',
  'pageForRetention',
  'listUndatedDeleted',
  'listArchivedAgentGroups',
  'listAgentSessionsInProjects',
  'findAgentSessionInProject',
  'listConversations',
  'listConversationUnion',
  'listArtifactMarkerContents',
  'listArtifactSets',
  'listAttachmentsAndCitedRecords',
  'listBranches',
  'listDeleted',
  'listDeletedSessions',
  'listCarriedAttachments',
  'listCitedRecordIds',
  'listReadRecordIds',
  'listRedactedRecordIds',
  'listRedactionRequests',
  'listUnfinishedRedactions',
  'redactionsSince',
  'listPurgeable',
  'listPurgeDue',
  'listRevocationOwed',
  'listSessionAttachmentRefs',
  'listErasureRequests',
  'listForOrg',
  'listIdleSessions',
  'listOwnedChatsHolding',
  'listOwnedForHandover',
  'listTakenFrom',
  'listSessionIdsAfter',
  'listForksOf',
  'listStaleBranches',
  'listByEmails',
  'listByFolders',
  'listByProject',
  'listByVirtualRecord',
  'listClientIdsActingAs',
  'listClientIdsActingAsCreator',
  'listClientCredentialsAppsCreatedBy',
  'listClientSecrets',
  'listDirectory',
  'listEnvelopes',
  'listEvents',
  'listExpiredTemporary',
  'listIdleRuns',
  'listFieldsByIds',
  'listFor',
  'listForApprover',
  'listForRelocate',
  'listIngestClientIds',
  'listInOrg',
  'listAccessForClientPage',
  'listLiveAccessForUser',
  'listLiveAuthConfigs',
  'listLiveByEmail',
  'listLiveByIds',
  'listLiveFieldsByIds',
  'listLiveForClient',
  'listLiveMembershipsByEmail',
  'listLiveOrgs',
  'listMembersPage',
  'listAnswerClosures',
  'listLabelledAnswers',
  'listMessageLabels',
  'listMessages',
  'listMessagesOfRuns',
  'listShareMarks',
  'listStepsOfRuns',
  'listMessagesOfSessions',
  'listNamesByIds',
  'listNamedActiveMembers',
  'listOwned',
  'listRemovedIdsByEmail',
  'listRemovedSincePage',
  'listServiceAccounts',
  'listSessionEndingPage',
  'listSessionEndingSince',
  'listSessions',
  'listSet',
  'searchActiveMembers',
  'listSignInEligible',
  'listSummariesByIds',
  'listTitles',
  'listUserSessionsAfter',
  'listVisible',
  'listVisibleSummaries',
  'listWithGroups',
  'listWithLinkedKb',
  'listWithLinkedKbForMember',
  'memberIdsOfTypes',
  'pageByConnector',
  'pageConnectorDocuments',
  'pageFlatEnvelopes',
  'resolveAgentClaimOrg',
  'pageOverVersioned',
  'pageUnderPrefix',
  'resolveClient',
  'resolveCodeOrg',
  'resolveDeviceOrg',
  'resolveRefresh',
  'resolveRefreshOrg',
  'resolveToken',
  'searchArchived',
  'stats',
  'summariesForUsers',
]);
/**
 * What of an answer is compared, per `repo.method` or per method, applied to BOTH answers before the diff. The write counters and
 * tokens of a document are store-local by design (and the copy lags), so only the row of `getWithFingerprintState` is compared.
 * PostgreSQL keys a credential by its account and keeps no Mongoose version (credential/types.ts), so those two are not compared.
 */
export const COMPARE_VIEW: Record<string, (v: unknown) => unknown> = {
  groupsOfUser: unordered,
  memberIdsOfTypes: unordered,
  summariesForUsers: unordered,
  'dashboard.findOpenableSummaries': unordered,
  'dashboard.readersOf': unordered,
  // these have no `_id`
  findHolders: (v) =>
    [...(v as AddressHolder[])].sort((a, b) =>
      a.accountId < b.accountId ? -1 : 1,
    ),
  listIngestClientIds: unordered,
  getWithFingerprintState: (v) => (v as { row?: unknown } | null)?.row ?? null,
  // Each store walks a connector's rows in an order, and with a cursor, of its own.
  'document.pageByConnector': () => null,
  'document.pageConnectorDocuments': () => null,
  // Which org runs a grant: MongoDB needs none and always answers null, PostgreSQL names it, so the two answers are not comparable.
  'identity-lookup.resolveCodeOrg': () => null,
  'identity-lookup.resolveRefreshOrg': () => null,
  'identity-lookup.resolveDeviceOrg': () => null,
  'identity.find': (v) => {
    if (v === null || typeof v !== 'object') return v;
    const {
      _id: _ignoredId,
      __v: _ignoredVersion,
      ...rest
    } = v as Record<string, unknown>;
    return rest;
  },
};
export const isReadMethod = (name: string): boolean => READ_METHODS.has(name);

export interface ShadowConfig {
  sample: number;
  timeoutMs: number;
  settleMs: number;
  maxInFlight: number;
}

export function shadowConfig(): ShadowConfig {
  const n = (v: string | undefined, d: number): number =>
    v !== undefined && v !== '' && Number.isFinite(Number(v)) ? Number(v) : d;
  return {
    sample: Math.min(
      1,
      Math.max(0, n(process.env.DOC_STORE_SHADOW_SAMPLE, 0.1)),
    ),
    timeoutMs: n(process.env.DOC_STORE_SHADOW_TIMEOUT_MS, 2000),
    settleMs: n(process.env.DOC_STORE_SHADOW_SETTLE_MS, 2000),
    maxInFlight: n(process.env.DOC_STORE_SHADOW_MAX_IN_FLIGHT, 8),
  };
}

const isTx = (
  a: unknown,
): a is { store: string; session?: { inTransaction?: () => boolean } } =>
  typeof a === 'object' &&
  a !== null &&
  (a as { store?: unknown }).store === 'mongo' &&
  'session' in a;

/** `_id`s of a result: of the object itself, or of the first elements of a list. Ids only, nothing else is read from the result. */
export function idsOf(v: unknown, max = 20): string[] {
  const one = (x: unknown): string[] =>
    x && typeof x === 'object' && '_id' in x ? [String(x._id)] : [];
  return Array.isArray(v) ? v.slice(0, max).flatMap(one) : one(v);
}

/** The paths of a difference, without the values that differ. */
export const pathsOf = (diffs: string[], max = 10): string[] =>
  diffs.slice(0, max).map((d) => d.split(/: /)[0] as string);

/** Runs a read in a PostgreSQL unit of work that is read-only; `tx` stands in for the Mongo transaction argument (only calls that were given one). */
export type RunPg = <T>(fn: (tx: unknown) => Promise<T>) => Promise<T>;

const defaultRunPg: RunPg = async (fn) => {
  const { PgUnitOfWork } = await import('./pg');
  const { getCurrentOrgId } = await import('../context/orgContext');
  return new PgUnitOfWork().run((tx) => fn(tx), {
    readOnly: true,
    preOrg: !getCurrentOrgId(),
  });
};

let inFlight = 0;
export const shadowInFlight = (): number => inFlight;

const call = (
  o: Record<string, (...a: unknown[]) => Promise<unknown>>,
  method: string,
  ...a: unknown[]
): Promise<unknown> => {
  const fn = o[method];
  if (typeof fn !== 'function') throw new Error(`no method ${method}`);
  return fn.apply(o, a);
};

const timed = async <T>(p: Promise<T>, ms: number): Promise<T | 'timeout'> => {
  let t: NodeJS.Timeout | undefined;
  try {
    return await Promise.race([
      p,
      new Promise<'timeout'>((r) => {
        t = setTimeout(() => {
          r('timeout');
        }, ms);
      }),
    ]);
  } finally {
    if (t) clearTimeout(t);
  }
};

async function shadowRead(
  repo: string,
  method: string,
  args: unknown[],
  first: unknown,
  mongo: Record<string, (...a: unknown[]) => Promise<unknown>>,
  pg: () => Record<string, (...a: unknown[]) => Promise<unknown>>,
  runPg: RunPg,
  cfg: ShadowConfig,
): Promise<void> {
  const count = (result: string): void => {
    emitPlatformEvent('docstore.shadow_read.compared', { repo, result });
  };
  const onPg = async (): Promise<unknown> => {
    const impl = pg();
    // a repository opens its own unit from its arguments (the organisation is one of them); only a transaction handed in from the
    // Mongo side needs a PostgreSQL one to stand in for it
    if (!args.some(isTx)) return call(impl, method, ...args);
    return runPg((tx) =>
      call(impl, method, ...args.map((a) => (isTx(a) ? tx : a))),
    );
  };
  try {
    let left = first;
    let right = await timed(onPg(), cfg.timeoutMs);
    if (right === 'timeout') {
      count('timeout');
      return;
    }
    const view =
      COMPARE_VIEW[`${repo}.${method}`] ??
      COMPARE_VIEW[method] ??
      ((v: unknown): unknown => v);
    let diffs = jsonDiff(view(left), view(right));
    if (diffs.length > 0 && !args.some(isTx)) {
      // the copy may be a moment behind: look again, on both sides, before calling it a difference
      await new Promise((r) => setTimeout(r, cfg.settleMs));
      left = await call(mongo, method, ...args);
      right = await timed(onPg(), cfg.timeoutMs);
      if (right === 'timeout') {
        count('timeout');
        return;
      }
      diffs = jsonDiff(view(left), view(right));
    }
    if (diffs.length === 0) {
      count('equal');
      return;
    }
    count('diff');
    Logger.getInstance({ service: 'DocStoreShadow' }).warn(
      'shadow read differs between MongoDB and PostgreSQL',
      {
        repo,
        method,
        differences: diffs.length,
        fields: pathsOf(diffs),
        ids: idsOf(left),
        idsOnPostgres: idsOf(right),
      },
    );
  } catch (e) {
    count('error');
    Logger.getInstance({ service: 'DocStoreShadow' }).debug(
      'shadow read failed',
      { repo, method, error: (e as Error).name },
    );
  }
}

/** The MongoDB repository, with sampled shadow reads on `pg()` (built on first use). */
export function shadowWrap<T extends object>(
  repo: string,
  mongo: T,
  pg: () => T,
  runPg: RunPg = defaultRunPg,
): T {
  let impl: T | undefined;
  const lazy = (): T => (impl ??= pg());
  return new Proxy(mongo, {
    get(target, prop, receiver) {
      const v = Reflect.get(target, prop, receiver) as unknown;
      if (typeof prop !== 'string' || typeof v !== 'function')
        return v as never;
      if (!isReadMethod(prop))
        return (v as (...a: unknown[]) => unknown).bind(target) as never;
      return ((...args: unknown[]) => {
        const result = (v as (...a: unknown[]) => unknown).apply(target, args);
        // A synchronous method keeps its synchronous answer: only a promise enters the shadow read.
        if (typeof (result as { then?: unknown } | null)?.then !== 'function')
          return result;
        return (result as Promise<unknown>).then((out) => {
          const cfg = shadowConfig();
          const open = args.some(
            (a) => isTx(a) && a.session?.inTransaction?.() === true,
          );
          if (
            !open &&
            inFlight < cfg.maxInFlight &&
            Math.random() < cfg.sample
          ) {
            inFlight += 1;
            void shadowRead(
              repo,
              prop,
              args,
              out,
              target as never,
              lazy as never,
              runPg,
              cfg,
            ).finally(() => {
              inFlight -= 1;
            });
          }
          return out;
        });
      }) as never;
    },
  });
}
