/**
 * When citations are checked (MEM-V2-CIT-3b, design 3.14): an answer's citations when someone views it, a record's
 * memory citations when it finishes indexing, and stale rows in a budgeted sweep that also deletes rows no citation
 * holds any more. The checks run in the query service's verifier; this module picks what to check and records the
 * results on the rows (`recordVerificationResults`).
 *
 * Nothing runs for an org without the agent harness (`orgHarnessOn`) and memory on: answer rows are no exception, so
 * an org that never turned the harness on gets no new work and no new rows.
 */
import {
  getCitationVerificationWriter,
  type CitationVerification,
  type CitationVerificationWriter,
} from '../../../libs/repositories/citation-verification';
import { forOrg } from '../../../libs/context/orgContext';
import { Logger } from '../../../libs/services/logger.service';
import { classifyError } from '../../../libs/utils/error-class';
import {
  agentHarnessSwitchedOn,
  citedMemorySourceOf,
  orgHarnessOn,
} from '../../agent-harness/config';
import { namesGraphRecord } from '../../../libs/repositories/conversation/record-redaction';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { getOrgMetricsJobRepository } from '../../../libs/repositories/org-metrics-job';
import { docStore } from '../../../libs/repositories/store-select';
import type { MemoryCitation } from '../../agent-harness/domain/memory';
import type { MemoryStore } from '../../agent-harness/ports/memory-store';
import type {
  JanitorBatchResult,
  JanitorTask,
} from '../../../libs/services/janitor/types';
import type {
  CitationVerifierPort,
  VerifierCitation,
} from '../adapters/query-citation-verifier';
import type {
  IMessageConsumer,
  StreamMessage,
} from '../../../libs/types/messaging.types';
import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import {
  CITATION_VERIFY_CONSUMER_GROUP,
  getMessageBrokerType,
} from '../../../libs/services/message-broker.factory';
import { PgQueueAdminService } from '../../../libs/services/pg-queue.service';
import { MessageBrokerType } from '../../../libs/types/messaging.types';
import { recordVerificationResults } from './citation-verifier.service';

const logger = Logger.getInstance({ service: 'Citation Verifier' });

/** Citations one view checks at most; the rest wait for a later view. */
export const VIEW_BUDGET = 20;
/** View checks in flight in one process; a view that finds them all busy checks nothing. */
export const VIEW_CONCURRENCY = 4;
/** A row checked more recently than this is not checked again on view. */
export const VIEW_MAX_AGE_MS = 24 * 3600_000;
/** Memories one indexing event reads at most (`citing` pages of `EVENT_PAGE`); the sweep covers the rest. */
export const EVENT_MEMORY_BUDGET = 1000;
export const EVENT_PAGE = 100;
/** Rows the sweep reads per batch, and checks per org per pass. */
export const SWEEP_PAGE = 200;
export const SWEEP_CHECKS_PER_ORG = 100;
/** A memory citation's row is stale this long after its last check, unless its policy says otherwise. */
export const SWEEP_MAX_AGE_MS = 7 * 24 * 3600_000;
export const CITATION_SWEEP_TASK = 'citationChecks';
/** Parked records the sweep checks again per org per pass. */
export const PARKED_PER_PASS = 20;

type CitedMemories = Pick<MemoryStore, 'citing' | 'citationsByIds'>;
type OrgPredicate = (orgId: string) => Promise<boolean>;

/** Records whose `recordIndexed` check kept failing, kept for the sweep to check again (never lost). */
export interface ParkedRecords {
  park(orgId: string, recordId: string): Promise<void>;
  parked(orgId: string, limit: number): Promise<string[]>;
  unpark(orgId: string, recordId: string): Promise<void>;
}

export interface CitationTriggerDeps {
  verifier: CitationVerifierPort | null;
  writer: () => CitationVerificationWriter;
  memories: CitedMemories | null;
  parking: ParkedRecords | null;
  harnessOn: OrgPredicate;
  memoryOn: OrgPredicate;
  now: () => number;
}

const defaults = (): CitationTriggerDeps => ({
  verifier: null,
  writer: getCitationVerificationWriter,
  memories: null,
  parking: null,
  harnessOn: (orgId) => orgHarnessOn(orgId),
  // Fail closed until the memory module records its policy.
  memoryOn: (orgId) =>
    citedMemorySourceOf()?.memoryOn(orgId) ?? Promise.resolve(false),
  now: Date.now,
});

/**
 * The trigger service: its dependencies and its own view checks in flight. Each configuration is a new service, so no
 * process, and no test, inherits another's slots (QA-CIT3b2-1).
 */
export class CitationTriggerService {
  viewsInFlight = 0;

  constructor(readonly deps: CitationTriggerDeps) {}

  /** Memory's citation reads: configured, else what the memory module recorded. */
  citedMemories(): CitedMemories | null {
    return this.deps.memories ?? citedMemorySourceOf()?.memories ?? null;
  }
}

let service = new CitationTriggerService(defaults());

/** Recorded at composition: the query-service client (es container), the memory store and policy (harness binders). */
export const configureCitationTriggers = (
  part: Partial<CitationTriggerDeps>,
): void => {
  service = new CitationTriggerService({ ...service.deps, ...part });
};

export const resetCitationTriggers = (): void => {
  service = new CitationTriggerService(defaults());
};

/** Whether the org's citations may be checked at all: the harness and memory on, and a verifier to ask. */
export async function citationChecksOn(
  orgId: string,
  deps: CitationTriggerDeps = service.deps,
): Promise<boolean> {
  if (deps.verifier === null || !orgId) return false;
  try {
    return (await deps.harnessOn(orgId)) && (await deps.memoryOn(orgId));
  } catch {
    return false;
  }
}

/** Checks the citations and records the results; counts what was written. */
async function checkAndRecord(
  orgId: string,
  citations: readonly VerifierCitation[],
  deps: CitationTriggerDeps = service.deps,
): Promise<number> {
  if (citations.length === 0 || deps.verifier === null) return 0;
  const results = await deps.verifier.verify(orgId, citations);
  return (await recordVerificationResults(orgId, results, deps.writer()))
    .written;
}

const lastCheck = (row: CitationVerification | undefined): number =>
  (row?.lastAttemptAt ?? row?.lastVerifiedAt)?.getTime() ?? 0;

/** A stored answer citation as the verifier reads it: its references only, from the citation row or its metadata. */
export function verifierCitationOf(stored: unknown): VerifierCitation | null {
  if (typeof stored !== 'object' || stored === null) return null;
  const row = stored as {
    _id?: unknown;
    citationType?: unknown;
    metadata?: Record<string, unknown>;
  };
  // A populated row's `_id` is an ObjectId; a plain one's a string.
  const citationId =
    typeof row._id === 'string'
      ? row._id
      : ((
          row._id as { toHexString?: () => string } | null | undefined
        )?.toHexString?.() ?? '');
  const metadata = row.metadata ?? {};
  if (!citationId) return null;
  const pick = (key: string): Record<string, unknown> =>
    metadata[key] === undefined ? {} : { [key]: metadata[key] };
  return {
    citationId,
    ...(typeof row.citationType === 'string'
      ? { citationType: row.citationType }
      : {}),
    ...pick('recordId'),
    ...pick('origin'),
    ...pick('sourceKind'),
    ...pick('externalRevisionId'),
    ...pick('blockId'),
    ...pick('blockHash'),
    ...pick('quote'),
  };
}

/** The populated citations of a page of messages, once each. */
export function citationsOfMessages(
  messages: ReadonlyArray<{
    citations?: ReadonlyArray<{ citationId?: unknown }>;
  }>,
): VerifierCitation[] {
  const seen = new Map<string, VerifierCitation>();
  for (const message of messages) {
    for (const ref of message.citations ?? []) {
      const citation = verifierCitationOf(ref.citationId);
      if (citation !== null && !seen.has(citation.citationId))
        seen.set(citation.citationId, citation);
    }
  }
  return [...seen.values()];
}

/**
 * Whether the verifier gives this citation a result at all: an indexed record or an attachment, never a web page, live
 * item, chat or generated file. The shared vectors' `verifierChecks` (`contracts/harness/vectors/citation-graph-record.json`)
 * hold Node to Python's `source_kind(...) in CHECKED_KINDS`: a blank kind reads as indexed, a `chat:` id as a chat.
 */
export function verifierChecks(citation: VerifierCitation): boolean {
  const kind =
    typeof citation.sourceKind === 'string'
      ? citation.sourceKind.trim().toLowerCase()
      : '';
  return (
    namesGraphRecord(citation.citationType, citation) &&
    !(
      typeof citation.recordId === 'string' &&
      citation.recordId.startsWith('chat:')
    ) &&
    (kind === '' || kind === 'indexed' || kind === 'attachment')
  );
}

/**
 * On view (design 3.14: "answer citations are verified on view"). Asynchronous: the caller does not await it and the
 * page never waits; the check runs after, bounded by `VIEW_BUDGET` citations (of the kinds the verifier answers),
 * `VIEW_CONCURRENCY` checks per process and the verifier client's timeout. Citations checked within `VIEW_MAX_AGE_MS`
 * are skipped. The gate is read before a slot is taken, so an org that gets no checks never holds one (QA-CIT3b2-9).
 * Returns the background work for a test to await.
 */
export async function checkOnView(
  orgId: string,
  citations: readonly VerifierCitation[],
): Promise<number> {
  const current = service;
  const { deps } = current;
  const checkable = citations.filter(verifierChecks);
  if (checkable.length === 0 || !(await citationChecksOn(orgId, deps)))
    return 0;
  if (current.viewsInFlight >= VIEW_CONCURRENCY) return 0;
  current.viewsInFlight += 1;
  try {
    const rows = await deps.writer().getVerifications(
      orgId,
      checkable.map((c) => c.citationId),
    );
    const now = deps.now();
    const due = checkable
      .filter((c) => now - lastCheck(rows.get(c.citationId)) >= VIEW_MAX_AGE_MS)
      .slice(0, VIEW_BUDGET);
    return await checkAndRecord(orgId, due, deps);
  } catch (error) {
    logger.warn('citation_verify.view_check_failed', {
      org_id: orgId,
      error_class: classifyError(error),
    });
    return 0;
  } finally {
    current.viewsInFlight -= 1;
  }
}

/**
 * A record finished indexing (`recordIndexed`): its memory citations are checked again, found through memory's own
 * reverse index (`citing`), page by page, at most `EVENT_MEMORY_BUDGET` memories. Throws when a read fails, so the
 * caller can count it; the sweep is the backstop.
 */
export async function checkRecordIndexed(
  orgId: string,
  recordId: string,
): Promise<number> {
  const { deps } = service;
  const memories = service.citedMemories();
  if (memories === null || !(await citationChecksOn(orgId, deps))) return 0;
  return forOrg(orgId, 'citation-verify:record-indexed', async () => {
    const cited = new Map<string, VerifierCitation>();
    let after: string | undefined;
    for (let read = 0; read < EVENT_MEMORY_BUDGET; read += EVENT_PAGE) {
      const page = await memories.citing(orgId, recordId, {
        limit: EVENT_PAGE,
        ...(after !== undefined ? { after } : {}),
      });
      for (const memory of page) {
        for (const citation of memory.citations ?? []) {
          if (citation.recordId === recordId)
            cited.set(citation.citationId, citation);
        }
      }
      if (page.length < EVENT_PAGE) break;
      after = page.at(-1)?.memoryId;
    }
    return checkAndRecord(orgId, [...cited.values()], deps);
  });
}

const OBJECT_ID = /^[0-9a-f]{24}$/i;

export interface CitationSweepOptions {
  listOrgIds: () => Promise<string[]>;
  /** Which of these ids are answer (or saved-search) citations still stored. */
  storedCitationIds: (orgId: string, ids: string[]) => Promise<Set<string>>;
  available: () => boolean;
}

const sweepDefaults: CitationSweepOptions = {
  listOrgIds: async () =>
    (await getOrgMetricsJobRepository().listLiveOrgs()).map((org) => org._id),
  storedCitationIds: async (orgId, ids) =>
    new Set(
      (await getConversationRepository().getCitations(ids, orgId)).map(
        (c) => c._id,
      ),
    ),
  // Background work only with the harness switched on; on PostgreSQL the org list needs the jobs role.
  available: () =>
    agentHarnessSwitchedOn() &&
    (docStore() === 'mongo' || !!process.env.PG_JOBS_URL),
};

/**
 * The budgeted sweep, as a leased janitor task (the janitor holds the lease, saves the cursor after each batch, so a
 * pass resumes where it stopped, and passes `ctx.now`). Org by org, row by row in citation-id order:
 * - a row whose citation neither memory nor the conversation store holds is deleted (QA-CIT2-7's orphans; for memory
 *   citations the only path, since the memory module does not write conversation tables);
 * - a memory citation's row older than its policy's `maxAgeMs` (else `SWEEP_MAX_AGE_MS`) is checked again, at most
 *   `SWEEP_CHECKS_PER_ORG` per org per pass: past it the pass goes on to the next org.
 * Answer rows are checked on view, never here. An org without the harness or memory on is skipped, rows and all.
 */
export function createCitationVerificationTask(
  overrides: Partial<CitationSweepOptions> = {},
): JanitorTask {
  const options = { ...sweepDefaults, ...overrides };
  return {
    name: CITATION_SWEEP_TASK,
    intervalMs: 3600_000,
    leased: true,
    defaultEnabled: true,
    // The rows hold no content and a deleted row only reads unverified again: not a destructive task.
    defaultDryRun: false,
    settingKeys: [],
    available: () => options.available(),
    async runBatch(ctx): Promise<JanitorBatchResult> {
      const result: JanitorBatchResult = {
        processed: 0,
        deleted: 0,
        skipped: 0,
        failed: 0,
        more: false,
      };
      let orgIds = Array.isArray(ctx.cursor.orgIds)
        ? (ctx.cursor.orgIds as string[])
        : undefined;
      let orgIndex = Number(ctx.cursor.orgIndex ?? 0);
      if (orgIds === undefined) {
        orgIds = await options.listOrgIds();
        orgIndex = 0;
      }
      const orgId = orgIds[orgIndex];
      if (orgId === undefined) {
        result.cursor = {};
        return result;
      }
      const nextOrg = (): JanitorBatchResult => ({
        ...result,
        more: true,
        cursor: { orgIds, orgIndex: orgIndex + 1 },
      });
      const { deps } = service;
      const memories = service.citedMemories();
      if (memories === null || !(await citationChecksOn(orgId, deps)))
        return nextOrg();
      const after =
        typeof ctx.cursor.after === 'string' ? ctx.cursor.after : undefined;
      const checked = Number(ctx.cursor.checked ?? 0);
      const job = `janitor:${CITATION_SWEEP_TASK}`;
      return forOrg(orgId, job, async () => {
        // An org's pass starts with the records whose `recordIndexed` check was parked; one kept failing stays parked.
        if (after === undefined && deps.parking !== null && !ctx.task.dryRun) {
          for (const recordId of await deps.parking.parked(
            orgId,
            PARKED_PER_PASS,
          )) {
            try {
              await checkRecordIndexed(orgId, recordId);
              await deps.parking.unpark(orgId, recordId);
            } catch (error) {
              result.failed += 1;
              ctx.logger.warn('citation_verify.parked_check_failed', {
                org_id: orgId,
                error_class: classifyError(error),
              });
            }
          }
        }
        const writer = deps.writer();
        const rows = await writer.listVerifications(orgId, {
          limit: SWEEP_PAGE,
          ...(after !== undefined ? { after } : {}),
        });
        if (rows.length === 0) return nextOrg();
        const ids = rows.map((row) => row.citationId);
        const held = new Map<string, MemoryCitation>(
          (await memories.citationsByIds(orgId, ids)).map((c) => [
            c.citationId,
            c,
          ]),
        );
        const stored = await options.storedCitationIds(
          orgId,
          ids.filter((id) => !held.has(id) && OBJECT_ID.test(id)),
        );
        const orphans = ids.filter((id) => !held.has(id) && !stored.has(id));
        result.processed = rows.length;
        result.deleted = ctx.task.dryRun
          ? orphans.length
          : await writer.deleteVerifications(orgId, orphans);
        const now = ctx.now.getTime();
        const budget = Math.max(0, SWEEP_CHECKS_PER_ORG - checked);
        const stale = rows.filter((row) => {
          const citation = held.get(row.citationId);
          const maxAge = row.policy.maxAgeMs ?? SWEEP_MAX_AGE_MS;
          return citation !== undefined && now - lastCheck(row) >= maxAge;
        });
        const due = stale.slice(0, budget);
        if (!ctx.task.dryRun && due.length > 0) {
          try {
            await checkAndRecord(
              orgId,
              due.map((row) => held.get(row.citationId) as VerifierCitation),
              deps,
            );
          } catch (error) {
            result.failed += due.length;
            ctx.logger.warn('citation_verify.sweep_check_failed', {
              org_id: orgId,
              error_class: classifyError(error),
            });
          }
        }
        result.skipped = stale.length - due.length;
        // Out of budget for this org in this pass: on to the next org. The next pass reaches the rows left, since
        // the ones checked now are no longer stale.
        if (due.length < stale.length || rows.length < SWEEP_PAGE)
          return nextOrg();
        return {
          ...result,
          more: true,
          cursor: {
            orgIds,
            orgIndex,
            after: rows.at(-1)?.citationId,
            checked: checked + due.length,
          },
        };
      });
    },
  };
}

export const RECORD_INDEXED = 'recordIndexed';
export const ENTITY_EVENTS_TOPIC = 'entity-events';
const ID = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$/;

/** A `recordIndexed` message's ids; anything else, or malformed, is null (never a throw). */
export function recordIndexedOf(
  value: unknown,
): { orgId: string; recordId: string } | null {
  let message: unknown = value;
  if (typeof message === 'string') {
    try {
      message = JSON.parse(message) as unknown;
    } catch {
      return null;
    }
  }
  if (typeof message !== 'object' || message === null) return null;
  const { eventType, payload } = message as {
    eventType?: unknown;
    payload?: unknown;
  };
  if (eventType !== RECORD_INDEXED || typeof payload !== 'object' || !payload)
    return null;
  const { orgId, recordId } = payload as {
    orgId?: unknown;
    recordId?: unknown;
  };
  return typeof orgId === 'string' &&
    ID.test(orgId) &&
    typeof recordId === 'string' &&
    ID.test(recordId)
    ? { orgId, recordId }
    : null;
}

/** Retries of a failed `recordIndexed` check before it is parked, and how long each attempt may take. */
export const EVENT_RETRY_DELAYS_MS = [1_000, 5_000];
/** Three attempts of 30 s and the delays stay inside the consumer's 120 s liveness (`createCitationVerifyMessageConsumer`). */
export const EVENT_ATTEMPT_DEADLINE_MS = 30_000;
/** How long a failed start waits before the next, the last one repeating. */
export const START_RETRY_DELAYS_MS = [1_000, 5_000, 30_000, 120_000];

export interface RecordIndexedTiming {
  retryDelaysMs: readonly number[];
  attemptDeadlineMs: number;
  startRetryDelaysMs: readonly number[];
  sleep: (ms: number) => Promise<void>;
}

const realTiming: RecordIndexedTiming = {
  retryDelaysMs: EVENT_RETRY_DELAYS_MS,
  attemptDeadlineMs: EVENT_ATTEMPT_DEADLINE_MS,
  startRetryDelaysMs: START_RETRY_DELAYS_MS,
  sleep: (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
};

/** `work`, or a rejection once `ms` pass; the work itself is not stopped. */
async function within<T>(work: Promise<T>, ms: number): Promise<T> {
  let timer: NodeJS.Timeout | undefined;
  try {
    return await Promise.race([
      work,
      new Promise<never>((_resolve, reject) => {
        timer = setTimeout(
          () => reject(new Error('the check outlasted its deadline')),
          ms,
        );
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Follows `recordIndexed` on `entity-events` in a work-queue group of its own (one Node process handles each event).
 * A failed check is tried again with backoff, each attempt within a deadline; still failing, the record is parked for
 * the sweep, and only then is the message acknowledged. A park that fails (the store is out) throws, so every broker
 * delivers the message again: an outage never acknowledges it as done (QA-CIT3b2-4).
 */
export class RecordIndexedSubscriber {
  private consumer: IMessageConsumer | null = null;
  private stopped = false;

  constructor(
    private readonly createConsumer: () => IMessageConsumer,
    private readonly timing: RecordIndexedTiming = realTiming,
  ) {}

  async start(): Promise<void> {
    if (this.consumer !== null) return;
    const consumer = this.createConsumer();
    await consumer.connect();
    await consumer.subscribe([ENTITY_EVENTS_TOPIC], false);
    await consumer.consume((message) => this.handle(message));
    this.consumer = consumer;
  }

  /** Starts, and while that fails tries again with backoff until it starts or is stopped. */
  async startWithRetry(): Promise<void> {
    const delays = this.timing.startRetryDelaysMs;
    for (let attempt = 0; !this.stopped; attempt += 1) {
      try {
        await this.start();
        return;
      } catch (error) {
        logger.warn('citation_verify.indexed_events_not_started', {
          error_class: classifyError(error),
        });
        await this.timing.sleep(
          delays[Math.min(attempt, delays.length - 1)] ?? 0,
        );
      }
    }
  }

  async stop(): Promise<void> {
    this.stopped = true;
    const consumer = this.consumer;
    this.consumer = null;
    if (consumer?.isConnected() === true) await consumer.disconnect();
  }

  async handle(message: StreamMessage<unknown>): Promise<void> {
    const event = recordIndexedOf(message.value);
    if (event === null) return;
    const { retryDelaysMs, attemptDeadlineMs, sleep } = this.timing;
    let failure: unknown;
    for (let attempt = 0; attempt <= retryDelaysMs.length; attempt += 1) {
      try {
        await within(
          checkRecordIndexed(event.orgId, event.recordId),
          attemptDeadlineMs,
        );
        return;
      } catch (error) {
        failure = error;
        const delay = retryDelaysMs[attempt];
        if (delay !== undefined) await sleep(delay);
      }
    }
    const parking = service.deps.parking;
    if (parking === null) throw failure;
    await parking.park(event.orgId, event.recordId);
    logger.warn('citation_verify.indexed_check_parked', {
      org_id: event.orgId,
      error_class: classifyError(failure),
    });
  }
}

const PARKED_DIRECTORY = '/services/citationVerify/parked';

/** The parked records in the key-value store, one key per org and record, holding when it was parked. */
export class KeyValueParkedRecords implements ParkedRecords {
  constructor(
    private readonly kv: Pick<
      KeyValueStoreService,
      'set' | 'delete' | 'listKeysInDirectory'
    >,
    private readonly now: () => number = Date.now,
  ) {}

  async park(orgId: string, recordId: string): Promise<void> {
    await this.kv.set(`${PARKED_DIRECTORY}/${orgId}/${recordId}`, {
      parkedAt: this.now(),
    });
  }

  async parked(orgId: string, limit: number): Promise<string[]> {
    const prefix = `${PARKED_DIRECTORY}/${orgId}/`;
    return (await this.kv.listKeysInDirectory(prefix))
      .map((key) => (key.startsWith(prefix) ? key.slice(prefix.length) : key))
      .filter((recordId) => ID.test(recordId))
      .sort()
      .slice(0, limit);
  }

  async unpark(orgId: string, recordId: string): Promise<void> {
    await this.kv.delete(`${PARKED_DIRECTORY}/${orgId}/${recordId}`);
  }
}

/**
 * With the harness switched off nothing reads the `citation-verify` group. On PostgreSQL a durable group keeps a delivery
 * row for every event on its topic, so it is dropped; Kafka and Redis keep only an offset or a pending list for a group.
 */
export async function dropCitationVerifyGroup(
  brokerType: MessageBrokerType = getMessageBrokerType(),
  admin: () => Pick<PgQueueAdminService, 'dropGroup'> = () =>
    new PgQueueAdminService(),
): Promise<void> {
  if (brokerType !== MessageBrokerType.POSTGRES) return;
  await admin().dropGroup(CITATION_VERIFY_CONSUMER_GROUP, ENTITY_EVENTS_TOPIC);
}
