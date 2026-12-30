import {
  detachedInterval,
  forOrg,
  spawnDetached,
} from '../../../../libs/context/orgContext';
import { opsMetrics } from '../../../../libs/metrics';
import { BrokerTopic } from '../../../../libs/types/messaging.types';
import type {
  IMessageConsumer,
  StreamMessage,
} from '../../../../libs/types/messaging.types';
import { PartPoisonError } from '../../domain/memory-parts';
import { harnessLogMeta, type HarnessLogger } from '../harness-log';
import type { ChatNodeReconciler } from './chat-node-reconciler';
import type { PartIngestion, PartSyncOutcome } from './part-ingestion';
import { deliveryHeartbeat } from '../../../../libs/services/delivery-heartbeat';

const parkedTotal = opsMetrics.createCounter({
  name: 'pipeshub_agent_harness_memory_parts_parked_total',
  help: 'Conversation changes whose content the parts registry cannot process, parked for the reconciliation',
  labelNames: ['reason'],
});
const retryExhaustedTotal = opsMetrics.createCounter({
  name: 'pipeshub_agent_harness_memory_parts_retry_exhausted_total',
  help: 'Conversation changes that still failed after every retry, parked for the reconciliation, by error class',
  labelNames: ['reason'],
});

const outageWaitTotal = opsMetrics.createCounter({
  name: 'pipeshub_agent_harness_memory_parts_outage_wait_total',
  help: 'Waits of a conversation change while the store did not answer its health probe (not counted as tries)',
  labelNames: ['reason'],
});

/**
 * What the consumer counts: a change parked without being applied (`poison`, `retry_exhausted`; the reconciliation
 * reads its conversation again), or a wait while the store is unreachable (`outage_wait`, which parks nothing).
 */
export type PartParkKind = 'poison' | 'retry_exhausted' | 'outage_wait';

const COUNTERS = {
  poison: parkedTotal,
  retry_exhausted: retryExhaustedTotal,
  outage_wait: outageWaitTotal,
} as const;
const countParked = (kind: PartParkKind, reason: string): void =>
  COUNTERS[kind].inc({ reason });

/** Waits while the store is unreachable: doubling from 1 s, at most 10 s. */
const outageWaitMs = (waits: number): number =>
  Math.min(1000 * 2 ** waits, 10_000);

/**
 * The waits between the tries of one conversation's change: five tries over about 17 s, less than Redis's reclaim
 * time (30 s) and Kafka's session timeout, so a slow change is never handed to a second consumer meanwhile.
 */
/** Well inside Kafka's 30 s session timeout and Redis's 30 s claim idle time. */
const DELIVERY_HEARTBEAT_MS = 5_000;

export const PART_RETRY_BACKOFF_MS: readonly number[] = [
  200, 1000, 4000, 12000,
];
export const PART_SYNC_ATTEMPTS = PART_RETRY_BACKOFF_MS.length + 1;

/**
 * The broker side of "retry by default": Kafka commits a change's offset only after it was applied (or parked), and
 * Redis brings an unacknowledged change back for about an hour (120 deliveries, 30 s apart) before setting it aside,
 * by which time the hourly reconciliation has read the conversation again.
 */
export const PART_CONSUMER_TUNING = {
  kafka: { manualCommit: true },
  // One entry per read: a consumer applies one conversation at a time, so a batch would leave the rest waiting.
  redis: { maxDeliveries: 120, readCount: 1 },
  // A group of its own on the PostgreSQL broker too: new in this release, so no deliveries wait in another group.
  postgresOwnGroup: true,
} as const;

/** Consumers per process (`MEMORY_PARTS_CONSUMERS`, 1–64, default 32): each applies one conversation's batch at a time. */
export const partConsumerCount = (
  raw: string | undefined = process.env.MEMORY_PARTS_CONSUMERS,
): number => {
  const n = Number(raw);
  return Number.isInteger(n) && n >= 1 ? Math.min(n, 64) : 32;
};

/** The consumer group the parts layer reads `conversation-changes` in; the Redis stream is trimmed behind it. */
export const PART_REGISTRY_GROUP = 'memory-part-registry';

/** Changes after which a conversation may be no chat record any more: its node's tombstone is checked at once. */
const TOMBSTONE_KINDS = new Set([
  'session.deleted',
  'session.memory',
  'session.owner',
]);

const MESSAGE_KINDS = new Set([
  'messages.added',
  'messages.rewritten',
  'messages.removed',
]);

export interface ConversationChangeEvent {
  orgId: string;
  sessionId: string;
  kind: string;
  messageIds: string[];
}

/** The change a `conversation.changed` envelope names, or null for anything else. */
export function changeOf(value: unknown): ConversationChangeEvent | null {
  let envelope: unknown = value;
  if (typeof value === 'string') {
    try {
      envelope = JSON.parse(value);
    } catch {
      return null;
    }
  }
  if (envelope === null || typeof envelope !== 'object') return null;
  const { eventType, payload } = envelope as {
    eventType?: unknown;
    payload?: unknown;
  };
  if (eventType !== 'conversation.changed' || payload === null) return null;
  if (typeof payload !== 'object') return null;
  const p = payload as Record<string, unknown>;
  if (typeof p['orgId'] !== 'string' || typeof p['sessionId'] !== 'string')
    return null;
  return {
    orgId: p['orgId'],
    sessionId: p['sessionId'],
    kind: typeof p['kind'] === 'string' ? p['kind'] : '',
    messageIds: Array.isArray(p['messageIds'])
      ? p['messageIds'].filter((id): id is string => typeof id === 'string')
      : [],
  };
}

interface Batch {
  orgId: string;
  sessionId: string;
  kinds: Set<string>;
  /** The rows to read again; `all` when any change named the conversation itself. */
  ids: Set<string> | 'all';
  waiters: Array<() => void>;
}

interface Ready {
  key: string;
  batch: Batch;
  /** Lets the conversation's next batch start. */
  done: () => void;
}

/** How long a ready batch waits for others to be applied with it, and the most applied together. */
const FLUSH_MS = 5;
const FLUSH_MAX = 100;
/** Inside a container's stop grace period, with room for the reconciler and the erasure worker that stop after it. */
export const STOP_WAIT_MS = 5_000;

/**
 * Follows `conversation-changes` in its own consumer group and brings the registry in line with each named
 * conversation. Several consumers share the group. Changes of one conversation that arrive while it is being worked on
 * are merged into one batch and applied once after it (the store is read again for each batch, so nothing is lost by
 * merging). Batches of different conversations that are ready together are applied together (`syncMany`: one read of
 * the revisions, one write of the holders).
 *
 * A delivery always ends acknowledged, so a broker consumer never crashes or stops on a change. A batch that fails is
 * split and each conversation applied on its own; one that still fails is tried PART_SYNC_ATTEMPTS times with backoff,
 * then parked as `retry_exhausted`. Content the registry's own code cannot process (`PartPoisonError`) is parked at
 * once. Both are counted (each its own counter) and logged without text; the reconciliation (at start and hourly) reads
 * a parked conversation again.
 */
export class PartChangeConsumer {
  private consumers: IMessageConsumer[] = [];
  private readonly queued = new Map<string, Batch>();
  private readonly tails = new Map<string, Promise<void>>();
  private readonly ready: Ready[] = [];
  private flushTimer: NodeJS.Timeout | null = null;
  private stopping = false;
  private starting: Promise<void> | null = null;
  /** Called on stop: held changes stop retrying, and their deliveries are left for another consumer. Each removes itself. */
  private readonly onStop = new Set<() => void>();

  constructor(
    private readonly ingestion: Pick<PartIngestion, 'syncMany'>,
    private readonly createConsumer: (index: number) => IMessageConsumer,
    private readonly logger: HarnessLogger,
    private readonly concurrency = 32,
    /** Counts a parked change by why it was parked and the error's class (never its text). */
    private readonly onParked: (
      kind: PartParkKind,
      reason: string,
    ) => void = countParked,
    private readonly wait: (ms: number) => Promise<void> = (ms) =>
      new Promise((resolve) => setTimeout(resolve, ms)),
    /** A cheap read of the store (`PartRegistry.ping`): it throws while the store is unreachable. */
    private readonly probe: () => Promise<void> = () => Promise.resolve(),
    /** Memory's chat nodes (CHAT-3): their tombstones; absent, nodes go only with the reconciliation. */
    private readonly chatNodes?: Pick<ChatNodeReconciler, 'removeIfGone'>,
    /** The longest `stop()` waits, for a start-up still in progress and the disconnects together. */
    private readonly stopWaitMs = STOP_WAIT_MS,
  ) {}

  /** Composition does not await `start()`: `stop()` waits for it, so a consumer it connects late is still let go. */
  start(): Promise<void> {
    if (this.starting === null) {
      const starting = this.startConsumers();
      this.starting = starting;
      starting.catch(() => {
        if (this.starting === starting) this.starting = null;
      });
    }
    return this.starting;
  }

  private async startConsumers(): Promise<void> {
    if (this.consumers.length > 0) return;
    // Read after each await (a stop can land in any of them): stopped, `stop()` disconnects what is tracked once this
    // returns, and nothing more subscribes or reads.
    const stopped = (): boolean => this.stopping;
    for (let i = 0; i < this.concurrency && !stopped(); i += 1) {
      const consumer = this.createConsumer(i);
      // Tracked before its setup, so a setup that fails part-way still lets it go.
      this.consumers.push(consumer);
      try {
        await consumer.connect();
        if (stopped()) {
          await this.letGo(consumer);
          return;
        }
        await consumer.subscribe([BrokerTopic.CONVERSATION_CHANGES], true);
        if (stopped()) {
          await this.letGo(consumer);
          return;
        }
        await consumer.consume((message) => this.handle(message));
      } catch (error) {
        await this.letGo(consumer);
        throw error;
      }
    }
  }

  /**
   * Untracks and disconnects one consumer. Disconnect is not gated on `isConnected()`: that is false while the
   * connection is down, and a skipped disconnect left the consumer running. A consumer `stop()` already let go is
   * disconnected again here, since its setup may have connected it after that (disconnect is idempotent).
   */
  private async letGo(consumer: IMessageConsumer): Promise<void> {
    const at = this.consumers.indexOf(consumer);
    if (at >= 0) this.consumers.splice(at, 1);
    await consumer.disconnect().catch(() => undefined);
  }

  async stop(): Promise<void> {
    this.stopping = true;
    for (const listener of [...this.onStop]) listener();
    this.releaseReady();
    // One bound for the whole stop, so composition reaches the reconciler and erasure worker stops behind it. The
    // streams clients retry without limit while the broker is down: a setup command, and a disconnect (which waits for
    // its read loop's queued read), can then wait for ever. A setup that ends later lets its consumer go (`letGo`).
    const deadline = Date.now() + this.stopWaitMs;
    if (this.starting !== null)
      await this.settlesBy(
        this.starting.catch(() => undefined),
        deadline,
      );
    const consumers = this.consumers;
    this.consumers = [];
    const disconnected = Promise.all(
      consumers.map((c) => c.disconnect().catch(() => undefined)),
    );
    if (!(await this.settlesBy(disconnected, deadline)))
      this.logger.warn(
        'memory_parts.consumer_stop_timed_out',
        harnessLogMeta('memory_parts.consumer_stop_timed_out', {
          consumers: consumers.length,
          waitMs: this.stopWaitMs,
        }),
      );
  }

  /** Whether `work` settled before `deadline`; it is not cancelled when it did not. */
  private async settlesBy(
    work: Promise<unknown>,
    deadline: number,
  ): Promise<boolean> {
    let timer: NodeJS.Timeout | undefined;
    const bound = new Promise<false>((resolve) => {
      timer = setTimeout(
        () => resolve(false),
        Math.max(0, deadline - Date.now()),
      );
    });
    try {
      return await Promise.race([work.then(() => true), bound]);
    } finally {
      clearTimeout(timer);
    }
  }

  async handle(message: StreamMessage<unknown>): Promise<void> {
    const change = changeOf(message.value);
    if (change === null) return;
    // A change can be held for as long as an outage lasts: keep the broker's claim on this delivery alive meanwhile.
    const beat = deliveryHeartbeat();
    const timer =
      beat === undefined
        ? undefined
        : detachedInterval(
            () => void beat().catch(() => undefined),
            DELIVERY_HEARTBEAT_MS,
          );
    try {
      // On stop the delivery is not acknowledged: another consumer takes it (a broker's disconnect waits for this).
      await this.untilStopped(this.apply(change), () => {
        throw new Error('part consumer stopping');
      });
    } finally {
      clearInterval(timer);
    }
  }

  /** Resolves once the change is applied or parked; never rejects, so the broker consumer never crashes or stops. */
  apply(change: ConversationChangeEvent): Promise<void> {
    if (TOMBSTONE_KINDS.has(change.kind)) this.tombstone(change);
    const key = `${change.orgId}:${change.sessionId}`;
    const rows =
      MESSAGE_KINDS.has(change.kind) && change.messageIds.length > 0
        ? change.messageIds
        : null;
    return new Promise<void>((resolve) => {
      const open = this.queued.get(key);
      if (open !== undefined) {
        open.kinds.add(change.kind);
        if (rows === null) open.ids = 'all';
        else if (open.ids !== 'all') for (const id of rows) open.ids.add(id);
        open.waiters.push(resolve);
        return;
      }
      const batch: Batch = {
        orgId: change.orgId,
        sessionId: change.sessionId,
        kinds: new Set([change.kind]),
        ids: rows === null ? 'all' : new Set(rows),
        waiters: [resolve],
      };
      this.queued.set(key, batch);
      const run = (this.tails.get(key) ?? Promise.resolve()).then(
        () =>
          new Promise<void>((done) => {
            // Stopped: not applied; the delivery was left unacknowledged for another consumer.
            if (this.stopping) {
              done();
              return;
            }
            this.ready.push({ key, batch, done });
            this.scheduleFlush();
          }),
      );
      this.tails.set(key, run);
      void run.finally(() => {
        if (this.tails.get(key) === run) this.tails.delete(key);
      });
    });
  }

  /** Not awaited: the parts never wait on the graph. A failure is logged and left to the next reconciliation. */
  private tombstone(change: ConversationChangeEvent): void {
    const nodes = this.chatNodes;
    if (nodes === undefined) return;
    void forOrg(change.orgId, 'memory-chat-nodes', () =>
      nodes.removeIfGone(change.orgId, change.sessionId),
    ).catch((error: unknown) => {
      this.logger.warn(
        'memory_chat_nodes.tombstone_failed',
        harnessLogMeta('memory_chat_nodes.tombstone_failed', {
          orgId: change.orgId,
          sessionId: change.sessionId,
          errorType: error instanceof Error ? error.name : typeof error,
        }),
      );
    });
  }

  /**
   * The timer is shared by every delivery whose batch is ready, so it carries none of their org contexts: started from
   * one delivery's, it would refuse to bind another org's batch (`OrgMismatch`). `sync` binds each org.
   */
  private scheduleFlush(): void {
    if (this.flushTimer !== null || this.stopping) return;
    this.flushTimer = spawnDetached(() =>
      setTimeout(() => {
        this.flushTimer = null;
        void this.flush();
      }, FLUSH_MS),
    );
  }

  /** On stop: batches waiting for the timer are released without being applied, and the timer is cancelled. */
  private releaseReady(): void {
    if (this.flushTimer !== null) clearTimeout(this.flushTimer);
    this.flushTimer = null;
    for (const { done } of this.ready.splice(0)) done();
  }

  private async flush(): Promise<void> {
    if (this.stopping) {
      this.releaseReady();
      return;
    }
    const taken = this.ready.splice(0, FLUSH_MAX);
    if (this.ready.length > 0) this.scheduleFlush();
    // From here on, changes of these conversations open their next batch.
    for (const { key, batch } of taken)
      if (this.queued.get(key) === batch) this.queued.delete(key);
    const byOrg = new Map<string, Ready[]>();
    for (const item of taken) {
      const group = byOrg.get(item.batch.orgId) ?? [];
      group.push(item);
      byOrg.set(item.batch.orgId, group);
    }
    await Promise.all(
      [...byOrg].map(([orgId, group]) => this.applyGroup(orgId, group)),
    );
  }

  /**
   * One batch of an org's conversations. A store or code failure of the whole batch is not blamed on all of them: the
   * batch is split and each conversation is applied on its own, so one that keeps failing never holds back or fails the
   * others. Nothing here rejects: a delivery always ends acknowledged, so a broker consumer never crashes or stops on a
   * change (on Kafka a rethrown error stops the consumer for good).
   */
  private async applyGroup(orgId: string, group: Ready[]): Promise<void> {
    try {
      let outcomes: PartSyncOutcome[];
      try {
        outcomes = await this.sync(orgId, group);
      } catch (error) {
        if (error instanceof PartPoisonError) {
          for (const item of group)
            this.park(orgId, item.batch, 'poison', error.name);
          return;
        }
        // Each on its own, with its own retries: the others register at their first try.
        await Promise.all(group.map((item) => this.applyAlone(orgId, item)));
        return;
      }
      this.settle(orgId, group, outcomes);
    } finally {
      for (const { done } of group) done();
    }
  }

  /**
   * One conversation, tried PART_SYNC_ATTEMPTS times with backoff, then parked as `retry_exhausted`. A failure while the
   * store does not answer its health probe is an outage, not a try: the change is held and tried again, however long
   * the outage lasts, so an outage parks nothing.
   */
  private async applyAlone(orgId: string, item: Ready): Promise<void> {
    let attempt = 0;
    let outageWaits = 0;
    for (;;) {
      // Stopped (during a wait, or before this try): nothing more is written; the delivery is left for redelivery.
      if (this.stopping) return;
      try {
        this.settle(orgId, [item], await this.sync(orgId, [item]));
        return;
      } catch (error) {
        const errorType = error instanceof Error ? error.name : typeof error;
        if (error instanceof PartPoisonError) {
          this.park(orgId, item.batch, 'poison', errorType);
          return;
        }
        if (!(await this.storeAnswers())) {
          this.onParked('outage_wait', errorType);
          await this.untilStopped(
            this.wait(outageWaitMs(outageWaits)),
            () => undefined,
          );
          outageWaits += 1;
          continue;
        }
        attempt += 1;
        const wait = PART_RETRY_BACKOFF_MS[attempt - 1];
        if (wait === undefined) {
          this.park(orgId, item.batch, 'retry_exhausted', errorType, attempt);
          return;
        }
        await this.untilStopped(this.wait(wait), () => undefined);
      }
    }
  }

  /** `work`, or `onStop` once the consumer stops first; the stop listener is removed when either settles. */
  private untilStopped<T>(work: Promise<T>, onStop: () => T): Promise<T> {
    if (this.stopping) return Promise.resolve().then(onStop);
    return new Promise<T>((resolve, reject) => {
      const listener = (): void => {
        try {
          resolve(onStop());
        } catch (error) {
          reject(error instanceof Error ? error : new Error(String(error)));
        }
      };
      this.onStop.add(listener);
      work.then(resolve, reject).finally(() => this.onStop.delete(listener));
    });
  }

  private async storeAnswers(): Promise<boolean> {
    try {
      await this.probe();
      return true;
    } catch {
      return false;
    }
  }

  private sync(orgId: string, group: Ready[]): Promise<PartSyncOutcome[]> {
    return forOrg(orgId, 'memory-parts', () =>
      this.ingestion.syncMany(
        orgId,
        group.map(({ batch }) => ({
          sessionId: batch.sessionId,
          ...(batch.ids === 'all' ? {} : { messageIds: [...batch.ids] }),
        })),
      ),
    );
  }

  private settle(
    orgId: string,
    group: Ready[],
    outcomes: PartSyncOutcome[],
  ): void {
    const poisoned = new Set(
      outcomes.filter((o) => 'poison' in o).map((o) => o.sessionId),
    );
    for (const { batch } of group) {
      if (poisoned.has(batch.sessionId))
        this.park(orgId, batch, 'poison', 'PartPoisonError');
      else for (const resolve of batch.waiters) resolve();
    }
  }

  /** Acknowledges the batch's changes without applying them: counted, logged without text, left to the reconciliation. */
  private park(
    orgId: string,
    batch: Batch,
    kind: PartParkKind,
    errorType: string,
    attempts?: number,
  ): void {
    this.onParked(kind, errorType);
    const event =
      kind === 'poison'
        ? 'memory_parts.change_parked'
        : 'memory_parts.change_retry_exhausted';
    this.logger.warn(
      event,
      harnessLogMeta(event, {
        orgId,
        sessionId: batch.sessionId,
        kind: [...batch.kinds].sort().join(','),
        errorType,
        attempts,
      }),
    );
    for (const resolve of batch.waiters) resolve();
  }
}
