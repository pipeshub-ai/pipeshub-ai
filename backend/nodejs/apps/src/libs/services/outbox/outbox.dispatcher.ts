import {
  forOrg,
  orgContextStorage,
  spawnDetached,
} from '../../context/orgContext';
import { signEnabled } from '../../context/envelope';
import { Logger } from '../logger.service';
import { IMessageProducer, StreamMessage } from '../../types/messaging.types';
import { getOutboxRepository } from '../../repositories/outbox';
import type { OutboxEventRow, OutboxStatus } from '../../repositories/outbox';
import { mongoStoreMoving } from '../../repositories/fence';

const DEFAULT_POLL_INTERVAL_MS = 2000;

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

/** The started dispatchers, for {@link kickOutbox}. */
const started = new Set<OutboxDispatcher>();

function backoffFor(attempts: number): Date {
  const delay = Math.min(BASE_BACKOFF_MS * 2 ** attempts, MAX_BACKOFF_MS);
  return new Date(Date.now() + delay);
}

/**
 * Delivers outbox events to the broker, one at a time and oldest first.
 *
 * Sequential on purpose. These events describe a sequence of changes to the
 * same entities — a user added, then updated, then deleted — and publishing
 * them in parallel would let the graph receive them out of order. The volume is
 * low enough that doing one at a time costs nothing worth having.
 *
 * Claiming is a single atomic update, so several application instances can run
 * this at once without two of them sending the same event.
 */
export class OutboxDispatcher {
  private timer: NodeJS.Timeout | null = null;
  private running = false;
  private rerun = false;
  private stopped = false;

  constructor(
    private readonly producer: IMessageProducer,
    private readonly logger: Logger,
    private readonly pollIntervalMs: number = DEFAULT_POLL_INTERVAL_MS,
    /** Told of each publish the broker failed, for a health view; never given the error. */
    private readonly onPublishFailed: () => void = () => undefined,
  ) {}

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
    this.logger.info('Outbox dispatcher started', {
      pollIntervalMs: this.pollIntervalMs,
    });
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
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
    while (this.running) {
      await new Promise((resolve) => setTimeout(resolve, 25));
    }
    this.logger.info('Outbox dispatcher stopped');
  }

  /**
   * Publishes everything currently due. Exposed so a test can drive a tick
   * directly instead of waiting on the timer.
   */
  async drain(): Promise<number> {
    // One pass at a time: a slow broker must not have ticks pile up behind it.
    // A call that lands meanwhile makes the running pass look once more, since
    // a kick's events may have committed after that pass's last empty claim.
    if (this.running) {
      this.rerun = true;
      return 0;
    }
    this.running = true;
    let delivered = 0;
    try {
      for (;;) {
        // a store move (F3): no claim while the fence is not active; what is unsent is copied with its state at the cut
        if (this.stopped || (await mongoStoreMoving())) break;
        const event = await this.claimNext();
        if (!event) {
          if (!this.rerun) break;
          this.rerun = false;
          continue;
        }
        const sent = await this.deliver(event);
        if (sent) delivered += 1;
      }
    } catch (error) {
      // The loop itself failing (the database is unreachable, say) is not the
      // same as an event failing, and must not stop future ticks.
      this.logger.error('Outbox dispatcher pass failed', {
        error: error instanceof Error ? error.message : String(error),
      });
    } finally {
      this.running = false;
    }
    return delivered;
  }

  /**
   * Takes the oldest due event that is free to go, and marks it as ours.
   * Atomic, so two instances cannot take the same row.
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
  private claimNext(): Promise<OutboxEventRow | null> {
    return getOutboxRepository().claimNext({
      leaseMs: CLAIM_LEASE_MS,
      candidateBatch: CANDIDATE_BATCH,
      maxScan: MAX_CANDIDATE_SCAN,
    });
  }

  private async deliver(event: OutboxEventRow): Promise<boolean> {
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
      const publish = (): Promise<void> =>
        this.producer.publish(event.topic, message);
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

    await getOutboxRepository().markPublished(event._id);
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

/** Counts by status, for a health endpoint or a metric. */
export function outboxBacklog(): Promise<Record<OutboxCountKey, number>> {
  return getOutboxRepository().statusCounts();
}

export type OutboxCountKey = OutboxStatus;
