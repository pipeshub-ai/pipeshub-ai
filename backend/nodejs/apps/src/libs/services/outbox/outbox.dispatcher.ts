import {
  forOrg,
  orgContextStorage,
  spawnDetached,
} from '../../context/orgContext';
import { signEnabled } from '../../context/envelope';
import {
  HEADER_REQUEST_ID,
  newSystemRoot,
  runWithRequestContext,
  sanitizeRootId,
} from '../../context/request-context';
import { Logger } from '../logger.service';
import {
  BrokerTopic,
  IMessageProducer,
  StreamMessage,
} from '../../types/messaging.types';
import {
  getOutboxRepository,
  isOutboxConnectionLost,
} from '../../repositories/outbox';
import type {
  OutboxEventRow,
  OutboxInsertStream,
  OutboxStatus,
  OutboxTopics,
} from '../../repositories/outbox';
import { onOutboxAppended } from '../../repositories/outbox/wake';
import { mongoStoreMoving } from '../../repositories/fence';
import { openOutboxInserts } from '../../repositories/outbox/mongo';
import { OUTAGE_ERROR_AFTER_MS, OutageLevel } from '../../utils/outage-level';
import { isReplicaSet } from '../../utils/replica-set';
import { docStore, fallbackList } from '../../repositories/store-select';

/**
 * The safety net, not the usual path: a row is normally picked up as soon as
 * it is written (`wakeOutbox`, and the insert stream on a replica set).
 */
const DEFAULT_POLL_INTERVAL_MS = 2000;

/** A broken insert stream is opened again after this, doubling up to the cap. */
const STREAM_RETRY_MIN_MS = 1_000;
const STREAM_RETRY_MAX_MS = 30_000;

/** First retry waits this long; each further one doubles it. */
const BASE_BACKOFF_MS = 1000;

/**
 * Backoff stops growing here. A broker that has been down for an hour is no
 * less likely to come back in the next five minutes than in the next hour, and
 * an unbounded delay would mean an event effectively never arriving.
 */
const MAX_BACKOFF_MS = 5 * 60 * 1000;

/**
 * Nothing is ever given up on. An earlier version parked an event as `failed`
 * after a number of attempts, which was a silent drop wearing a different
 * hat — the claim query never looks at `failed` rows, so parking one deleted
 * it in all but name, which is the bug this whole mechanism exists to remove.
 *
 * The reason given for parking was head-of-line blocking, and it was wrong: a
 * failed event is already `pending` with a future retry time, so newer due
 * events are claimed in the same pass regardless. Nothing was being unblocked.
 *
 * `failed` remains in the schema as a state an operator can set by hand to
 * stop a genuinely undeliverable message. The dispatcher never sets it.
 */
const ALERT_AFTER_ATTEMPTS = 5;

/**
 * A claim older than this is treated as abandoned. The holder died mid-publish,
 * and without this the row would sit in `publishing` forever.
 */
const CLAIM_LEASE_MS = 60 * 1000;

/** How many due rows are read at a time while looking for an unblocked one. */
const CANDIDATE_BATCH = 20;

/**
 * How far to walk before giving up for this pass.
 *
 * Paging matters more than the cap. Blocked rows are themselves due — it is
 * their predecessor that is in backoff — so after an outage the front of the
 * queue is full of them, and reading a single batch would return nothing but
 * blocked rows and starve unrelated entities until those predecessors came
 * due. The walk continues past them; the cap only stops one tick turning into
 * a scan of an enormous backlog.
 */
const MAX_CANDIDATE_SCAN = 500;

const OBJECT_ID = /^[0-9a-f]{24}$/i;

/**
 * With `ENVELOPE_SIGN` on, the stored event as an object and the org to sign it under: the top-level `payload.orgId`
 * of its `{eventType, payload}` envelope, and nothing else (an `orgId` nested deeper is data about something else, and
 * the ordering key is not the event). The producer signs only an object published with an org bound, and a consumer
 * that enforces the envelope drops anything unsigned, so an event stored as text would never arrive there. The outbox
 * row id becomes the event id, so a row published again (the broker took it, the mark did not land) is recognised.
 * Null when signing is off or the event names no org: it is sent as stored, as before.
 */
function signedValueOf(
  event: OutboxEventRow,
): { value: Record<string, unknown>; orgId: string } | null {
  if (!signEnabled()) return null;
  let value: unknown;
  try {
    value = JSON.parse(event.value);
  } catch {
    return null;
  }
  if (value === null || typeof value !== 'object' || Array.isArray(value))
    return null;
  const payload = (value as { payload?: unknown }).payload;
  if (payload === null || typeof payload !== 'object' || Array.isArray(payload))
    return null;
  const orgId = (payload as { orgId?: unknown }).orgId;
  if (typeof orgId !== 'string' || !OBJECT_ID.test(orgId)) return null;
  return {
    value: { ...(value as Record<string, unknown>), eventId: event._id },
    orgId,
  };
}

/** The started dispatchers, for {@link kickOutbox} and {@link wakeOutbox}. */
const started = new Set<OutboxDispatcher>();

function backoffFor(attempts: number): Date {
  const delay = Math.min(BASE_BACKOFF_MS * 2 ** attempts, MAX_BACKOFF_MS);
  return new Date(Date.now() + delay);
}

export type { OutboxInsertStream };
export { openOutboxInserts };

export type OutboxInsertStreamOpener = () => OutboxInsertStream;

export interface OutboxDispatcherOptions {
  /**
   * Where other instances' rows are heard of. Defaults to the insert stream
   * on a replica set, and nothing on a standalone server, which has no change
   * streams (and is one instance anyway). `null` turns it off.
   */
  inserts?: OutboxInsertStreamOpener | null;
  /** The topics this dispatcher delivers (a lane); absent: every topic. */
  topics?: OutboxTopics;
  /**
   * How many rows it delivers at once. Order per entity still holds: a row being published holds back the later rows
   * of its `orderingKey`, so parallel passes only ever take rows of different entities. Default 1.
   */
  concurrency?: number;
  /**
   * How many rows one claim takes (each the oldest undelivered of its entity) and publishes together. Default 1: one
   * row per claim. A lane whose rows arrive faster than a claim per row can take them sets more.
   */
  batch?: number;
  /** Names the lane in its log lines. */
  name?: string;
}

/** What a wake needs of a store session: to hear when it ends. */
interface EndingSession {
  once(event: 'ended', listener: () => void): unknown;
}

/** Sessions already waiting to wake them, so a transaction writing several rows wakes them once. */
const waitingSessions = new WeakSet<EndingSession>();

/**
 * Tells this process's dispatchers that a row was just written, so it goes
 * out now rather than at the next tick. Call it after the write.
 *
 * With a session the row cannot be claimed until its transaction commits, so
 * the wake waits for the session to end, which the callers do right after
 * committing. A session never ended leaves the row to the tick.
 */
export function wakeOutbox(session?: EndingSession | null): void {
  if (!session) {
    for (const dispatcher of started) dispatcher.wake();
    return;
  }
  if (waitingSessions.has(session)) return;
  waitingSessions.add(session);
  session.once('ended', () => wakeOutbox());
}

/**
 * Delivers outbox events to the broker, oldest first: one at a time unless
 * `concurrency` says more.
 *
 * Order per entity is what matters. These events describe a sequence of changes
 * to the same entities — a user added, then updated, then deleted — and the
 * claim never hands out a row while an older one of its entity is undelivered,
 * so parallel passes only publish rows of different entities.
 *
 * A dispatcher may serve some topics only (a lane): conversation change rows,
 * one per conversation write, have their own, so a bulk write's thousands of
 * rows never wait in front of a run dispatch.
 *
 * Claiming is a single atomic update, so several application instances can run
 * this at once without two of them sending the same event.
 */
export class OutboxDispatcher {
  private timer: NodeJS.Timeout | null = null;
  /** Passes delivering now: up to `concurrency`. */
  private running = 0;
  private rerun = false;
  private stopped = false;
  private readonly openInserts: OutboxInsertStreamOpener | undefined;
  private stream: OutboxInsertStream | undefined;
  private streamTimer: NodeJS.Timeout | null = null;
  private streamRetryMs = STREAM_RETRY_MIN_MS;
  private readonly topics: OutboxTopics | undefined;
  private readonly concurrency: number;
  private readonly batch: number;
  private readonly name: string;
  private unsubscribe: (() => void) | undefined;
  /** The database being away, shared by the parallel passes: a claim that succeeds ends it. */
  private readonly storeOutage = new OutageLevel(OUTAGE_ERROR_AFTER_MS, {
    seesRecovery: true,
  });

  constructor(
    private readonly producer: IMessageProducer,
    private readonly logger: Logger,
    private readonly pollIntervalMs: number = DEFAULT_POLL_INTERVAL_MS,
    /** Told of each publish the broker failed, for a health view; never given the error. */
    private readonly onPublishFailed: () => void = () => undefined,
    options: OutboxDispatcherOptions = {},
  ) {
    this.openInserts =
      options.inserts === undefined
        ? // Only a MongoDB outbox has an insert stream; on PostgreSQL the in-process wake and the poll deliver.
          isReplicaSet() &&
          (docStore() === 'mongo' || fallbackList().has('outbox'))
          ? openOutboxInserts
          : undefined
        : (options.inserts ?? undefined);
    this.topics = options.topics;
    this.concurrency = Math.max(1, Math.floor(options.concurrency ?? 1));
    this.batch = Math.max(1, Math.floor(options.batch ?? 1));
    this.name = options.name ?? 'outbox';
  }

  start(): void {
    if (this.timer) return;
    this.stopped = false;
    // the timer outlives the caller: a tick must not carry whichever org was bound when it was created
    this.timer = spawnDetached(() =>
      setInterval(() => {
        void this.drain();
      }, this.pollIntervalMs),
    );
    // Long enough between ticks that holding the event loop open would delay
    // shutdown for no reason.
    this.timer.unref();
    started.add(this);
    // A store that commits rows in this process (PostgreSQL) says so, as the insert stream does on MongoDB.
    this.unsubscribe = onOutboxAppended(() => this.wake());
    this.watchInserts();
    this.logger.info('Outbox dispatcher started', {
      lane: this.name,
      concurrency: this.concurrency,
      batch: this.batch,
      pollIntervalMs: this.pollIntervalMs,
      wakesOnInsert: this.openInserts !== undefined,
    });
  }

  /**
   * Runs a pass now instead of at the next tick. A pass already running goes
   * round once more when it ends: the row that woke it may have been written
   * after that pass last looked.
   */
  wake(): void {
    if (this.stopped || !this.timer) return;
    // As `kickOutbox`: the pass must not carry whichever org the waker had bound.
    spawnDetached(() => void this.drain());
  }

  /**
   * Stops accepting work and waits for the pass in flight.
   *
   * The wait matters because the caller disposes the containers next, and one
   * of them disconnects the very producer a running pass is publishing
   * through. Returning early would turn an ordinary shutdown into a failed
   * publish and a retry on the next boot.
   */
  async stop(): Promise<void> {
    this.stopped = true;
    started.delete(this);
    this.unsubscribe?.();
    this.unsubscribe = undefined;
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
    if (this.streamTimer) {
      clearTimeout(this.streamTimer);
      this.streamTimer = null;
    }
    const stream = this.stream;
    this.stream = undefined;
    await stream?.close().catch(() => undefined);
    while (this.running > 0) {
      await new Promise((resolve) => setTimeout(resolve, 25));
    }
    this.logger.info('Outbox dispatcher stopped', { lane: this.name });
  }

  /**
   * Publishes everything currently due. Exposed so a test can drive a tick
   * directly instead of waiting on the timer.
   */
  async drain(): Promise<number> {
    // One pass at a time: a slow broker must not have ticks pile up behind it.
    // A call that lands meanwhile makes the running pass look once more, since
    // a kick's events may have committed after that pass's last empty claim.
    if (this.running > 0) {
      this.rerun = true;
      return 0;
    }
    this.running = this.concurrency;
    const passes = await Promise.all(
      Array.from({ length: this.concurrency }, () => this.pass()),
    );
    return passes.reduce((sum, n) => sum + n, 0);
  }

  /** Claims and delivers until nothing is due; one of the `concurrency` passes of a drain. */
  private async pass(): Promise<number> {
    let delivered = 0;
    try {
      for (;;) {
        // a store move (F3): no claim while the fence is not active; what is unsent is copied with its state at the cut
        if (this.stopped || (await mongoStoreMoving())) break;
        const events = await this.claim();
        this.storeOutage.recovered();
        if (events.length === 0) {
          if (!this.rerun) break;
          this.rerun = false;
          continue;
        }
        delivered += await this.deliverClaim(events);
      }
    } catch (error) {
      // The loop itself failing (the database is unreachable, say) is not the
      // same as an event failing, and must not stop future ticks.
      const message = error instanceof Error ? error.message : String(error);
      if (isOutboxConnectionLost(error)) {
        // The next tick tries again: a WARNING each, one ERROR if the database stays away.
        const level = this.storeOutage.failed();
        this.logger[level]('Outbox dispatcher pass failed', {
          error: message,
          down_ms: this.storeOutage.downMs(),
        });
      } else {
        this.logger.error('Outbox dispatcher pass failed', { error: message });
      }
    } finally {
      this.running -= 1;
    }
    return delivered;
  }

  /**
   * Publishes one claim's rows together (they are of different entities) and marks each as soon as it is out, so a
   * slow row never holds back the next row of a faster one's entity. Marks that come due while one is being written go
   * in the next single write. Returns only once every publish and mark has settled, so `stop()` never sees the pass
   * end beneath a publish still running; the first failure is raised after that.
   */
  private async deliverClaim(events: OutboxEventRow[]): Promise<number> {
    const repo = getOutboxRepository();
    let due: string[] = [];
    let writing: Promise<void> = Promise.resolve();
    const mark = (id: string): Promise<void> => {
      due.push(id);
      if (due.length > 1) return writing;
      writing = writing
        .catch(() => undefined)
        .then(() => {
          const ids = due;
          due = [];
          const [only] = ids;
          return ids.length === 1 && only !== undefined
            ? repo.markPublished(only)
            : repo.markPublishedMany(ids);
        });
      return writing;
    };
    const outcomes = await Promise.allSettled(
      events.map(async (event) => {
        if (!(await this.publish(event))) return false;
        await mark(event._id);
        return true;
      }),
    );
    const failed = outcomes.find(
      (o): o is PromiseRejectedResult => o.status === 'rejected',
    );
    if (failed !== undefined) throw failed.reason;
    return outcomes.filter((o) => o.status === 'fulfilled' && o.value).length;
  }

  /**
   * Opens the insert stream, if there is one. It only wakes: the tick still
   * delivers everything while it is down, so a missed insert costs at most one
   * poll interval, and no resume point is kept.
   */
  private watchInserts(): void {
    const open = this.openInserts;
    if (!open || this.stopped) return;
    let stream: OutboxInsertStream;
    try {
      stream = open();
    } catch (error) {
      this.insertsLost(undefined, error);
      return;
    }
    this.stream = stream;
    stream.on('change', () => {
      if (this.stream !== stream) return;
      this.streamRetryMs = STREAM_RETRY_MIN_MS;
      this.wake();
    });
    stream.on('error', (error) => this.insertsLost(stream, error));
    stream.on('close', () => this.insertsLost(stream));
  }

  private insertsLost(
    stream: OutboxInsertStream | undefined,
    error?: unknown,
  ): void {
    if (stream !== undefined && this.stream !== stream) return;
    this.stream = undefined;
    if (stream) void stream.close().catch(() => undefined);
    if (this.stopped || !this.timer) return;
    this.logger.warn(
      'Outbox insert stream stopped; the poll still delivers, and it opens again',
      {
        retryInMs: this.streamRetryMs,
        error:
          error === undefined
            ? undefined
            : error instanceof Error
              ? error.message
              : // eslint-disable-next-line @typescript-eslint/no-base-to-string -- whatever was thrown, as text
                String(error),
      },
    );
    this.streamTimer = setTimeout(() => {
      this.streamTimer = null;
      this.watchInserts();
    }, this.streamRetryMs);
    this.streamTimer.unref();
    this.streamRetryMs = Math.min(this.streamRetryMs * 2, STREAM_RETRY_MAX_MS);
  }

  /**
   * Takes the oldest due event that is free to go (with `batch`, up to that
   * many, one per entity), and marks it as ours. Atomic per row, so two
   * instances cannot take the same row.
   *
   * "Free to go" means nothing older about the same entity is still
   * undelivered. Without that check the order this class claims to keep does
   * not survive a failure: a failed event goes back to `pending` with a future
   * retry time, and the next pass would happily deliver a later event about
   * the same user — an update, or a deletion — ahead of it.
   *
   * Candidates are considered oldest first and the first unblocked one is
   * taken, so one stuck entity delays only its own events.
   */
  private async claim(): Promise<OutboxEventRow[]> {
    const opts = {
      leaseMs: CLAIM_LEASE_MS,
      candidateBatch: CANDIDATE_BATCH,
      maxScan: MAX_CANDIDATE_SCAN,
      ...(this.topics ? { topics: this.topics } : {}),
    };
    if (this.batch > 1)
      return getOutboxRepository().claimBatch(opts, this.batch);
    const event = await getOutboxRepository().claimNext(opts);
    return event ? [event] : [];
  }

  /** Publishes one event; a failure is recorded for its retry and answers false. */
  private async publish(event: OutboxEventRow): Promise<boolean> {
    const signed = signedValueOf(event);
    const message: StreamMessage<string | Record<string, unknown>> = {
      key: event.key,
      value: signed ? signed.value : event.value,
      headers: event.headers,
    };

    try {
      if (!this.producer.isConnected()) {
        await this.producer.connect();
      }
      // Under the id of the work that stored the event, so the message's envelope carries it on.
      const publish = (): Promise<void> =>
        runWithRequestContext(
          {
            rootId:
              sanitizeRootId(event.headers?.[HEADER_REQUEST_ID]) ??
              newSystemRoot(),
          },
          () => this.producer.publish(event.topic, message),
        );
      // Bound to the event's own org, and to nothing around it, so the producer signs it under that org alone.
      await (signed
        ? orgContextStorage.exit(() =>
            forOrg(signed.orgId, 'outbox-dispatcher', publish),
          )
        : publish());
    } catch (error) {
      await this.recordFailure(event, error);
      return false;
    }
    return true;
  }

  private async recordFailure(
    event: OutboxEventRow,
    error: unknown,
  ): Promise<void> {
    const attempts = event.attempts + 1;
    const message = error instanceof Error ? error.message : String(error);
    this.onPublishFailed();

    await getOutboxRepository().markFailed(event._id, {
      attempts,
      nextAttemptAt: backoffFor(attempts),
      lastError: message,
    });

    // Quiet while it still looks like a blip, loud once it does not. This is
    // the visibility the old code lacked: a failure here is on the record and
    // can be alerted on, rather than swallowed behind a success.
    const detail = {
      outboxId: event._id,
      topic: event.topic,
      key: event.key,
      attempts,
      error: message,
    };
    if (attempts >= ALERT_AFTER_ATTEMPTS) {
      this.logger.error(
        'Outbox event still failing to publish; it will keep retrying',
        detail,
      );
    } else {
      this.logger.warn('Outbox event failed to publish; will retry', detail);
    }
  }
}

/**
 * Delivers what is due now rather than at the next tick, for a write whose
 * caller acts on its events at once (a new organisation's first request needs
 * its admin in the permission graph). The timer stays the fallback.
 */
export function kickOutbox(): void {
  for (const dispatcher of started) {
    spawnDetached(() => void dispatcher.drain());
  }
}

/** Change rows one claim of their lane takes: at 100 conversation writes a second, one claim per row fell behind. */
const CHANGE_LANE_BATCH = 100;

/** The conversation change lane's parallel passes from its setting: 4 when unset or not a number, held to 1..16. */
export function changeLaneConcurrency(raw: string | undefined): number {
  const n = Number.parseInt(raw ?? '', 10);
  return Number.isFinite(n) ? Math.min(16, Math.max(1, n)) : 4;
}

/**
 * The application's dispatchers, started: every topic but conversation change rows, and a lane of their own for those
 * (one row per conversation write), so a bulk delete's thousands of rows never queue in front of a run dispatch.
 */
export function startOutboxDispatchers(
  producer: IMessageProducer,
  logger: Logger,
  onPublishFailed: () => void = () => undefined,
  pollIntervalMs: number = DEFAULT_POLL_INTERVAL_MS,
): [OutboxDispatcher, OutboxDispatcher] {
  const changeRows = [BrokerTopic.CONVERSATION_CHANGES];
  const all = new OutboxDispatcher(
    producer,
    logger,
    pollIntervalMs,
    onPublishFailed,
    {
      topics: { except: changeRows },
    },
  );
  const lane = new OutboxDispatcher(
    producer,
    logger,
    pollIntervalMs,
    onPublishFailed,
    {
      topics: { only: changeRows },
      batch: CHANGE_LANE_BATCH,
      concurrency: changeLaneConcurrency(
        process.env.CONVERSATION_CHANGES_DISPATCH_CONCURRENCY,
      ),
      name: BrokerTopic.CONVERSATION_CHANGES,
    },
  );
  all.start();
  lane.start();
  return [all, lane];
}

/** Counts by status, for a health endpoint or a metric. */
export function outboxBacklog(): Promise<Record<OutboxCountKey, number>> {
  return getOutboxRepository().statusCounts();
}

export type OutboxCountKey = OutboxStatus;
