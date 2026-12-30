import {
  bindOrgContext,
  detachedInterval,
} from '../../../libs/context/orgContext';
import { carries, CHAT_LIVE_CHANNEL, LiveDelta } from '../projection/frames';
import {
  LiveBus,
  LiveBusSubscription,
  LiveChannel,
  LiveFrame,
  LiveSink,
  RetainedDeltas,
} from '../ports/live-bus';
import { LiveBusEraser } from '../ports/session-erasure';

interface RunBuffer<F> {
  deltas: F[];
  /** Position of `deltas[0]` among everything the run published. */
  first: number;
  /** Of each of `deltas`, in characters of JSON; `chars` is their sum. */
  sizes: number[];
  chars: number;
  publishedAt: number;
}

export interface LiveBufferLimits {
  /** A run's buffer lapses this long after its last frame. */
  ttlMs: number;
  /** Over it, a run loses its oldest frames. */
  runChars: number;
  /** Over it, the runs that published longest ago lose their buffers. */
  totalChars: number;
  now: () => number;
}

/** The Redis streams' own expiry (`LIVE_TTL_S` in harness_core/journal/types.py). */
export const LIVE_TTL_MS = 3_600_000;
/** `ACTIVITY_BUFFER_FRAMES` in app/harness/livebus.py. */
export const ACTIVITY_BUFFER_FRAMES = 4_000;
export const LIVE_BUFFER_LIMITS: Readonly<LiveBufferLimits> = Object.freeze({
  ttlMs: LIVE_TTL_MS,
  runChars: 4 * 1024 * 1024,
  totalChars: 32 * 1024 * 1024,
  now: () => Date.now(),
});
const SWEEP_MS = 60_000;

interface Follower<F> {
  /** Position of the next delta to deliver. */
  next: number;
  deliver: (deltas: F[]) => void;
}

/**
 * In-process LiveBus: tests, and an install without a Redis server. A cursor
 * is a position in the run's publish order, so following from `read`'s cursor
 * also delivers what was published between the read and the follow, as the
 * Redis stream's entry ids do. What it drops (expiry, a limit) a reader
 * takes from the journal.
 */
export class InMemoryLiveBus<F extends LiveFrame = LiveDelta>
  implements LiveBus<F>, LiveSink<F>, LiveBusEraser
{
  /** Least recently published first. */
  private readonly runs = new Map<string, RunBuffer<F>>();
  private totalChars = 0;
  /**
   * Where a run with no buffer starts: past every position of the buffers dropped so far, so a cursor taken before
   * its run's buffer lapsed never skips what follows, and nothing is kept per lapsed run.
   */
  private base = 0;
  private readonly limits: LiveBufferLimits;
  private sweeper: NodeJS.Timeout | null = null;
  private readonly followers = new Map<string, Set<Follower<F>>>();
  private readonly channel: LiveChannel<F>;
  failing: Error | null = null;

  /** Without `channel`: the chat's token deltas, which is what `F` defaults to. */
  constructor(
    private readonly maxlen = 8_000,
    channel?: LiveChannel<F>,
    limits: Partial<LiveBufferLimits> = {},
  ) {
    this.limits = { ...LIVE_BUFFER_LIMITS, ...limits };
    this.channel =
      channel ??
      (CHAT_LIVE_CHANNEL as LiveChannel<LiveFrame> as LiveChannel<F>);
  }

  /** A kind the channel does not carry is never stored, as the Redis reader never decodes it. */
  publish(delta: F): void {
    if (!carries(this.channel, delta.kind)) return;
    const now = this.limits.now();
    const buffer = this.runs.get(delta.runId) ?? {
      deltas: [],
      first: this.base,
      sizes: [],
      chars: 0,
      publishedAt: now,
    };
    const size = JSON.stringify(delta.data).length;
    buffer.deltas.push(delta);
    buffer.sizes.push(size);
    buffer.chars += size;
    buffer.publishedAt = now;
    this.totalChars += size;
    this.trim(buffer);
    // Moved to the end: the map stays in the order the runs last published.
    this.runs.delete(delta.runId);
    this.runs.set(delta.runId, buffer);
    this.sweep();
    this.sweeper ??= detachedInterval(
      () => {
        this.sweep();
      },
      SWEEP_MS,
      { name: 'live-bus' },
    );
    for (const follower of this.followers.get(delta.runId) ?? []) {
      this.drain(delta.runId, follower);
    }
  }

  private trim(buffer: RunBuffer<F>): void {
    let over = Math.max(0, buffer.deltas.length - this.maxlen);
    let freed = 0;
    for (let i = 0; i < over; i += 1) freed += buffer.sizes[i] ?? 0;
    while (
      buffer.chars - freed > this.limits.runChars &&
      over < buffer.deltas.length - 1
    ) {
      freed += buffer.sizes[over] ?? 0;
      over += 1;
    }
    if (over === 0) return;
    buffer.deltas.splice(0, over);
    buffer.sizes.splice(0, over);
    buffer.first += over;
    buffer.chars -= freed;
    this.totalChars -= freed;
  }

  /** Drops what lapsed and, over the total, the runs that published longest ago. */
  private sweep(): void {
    const lapsed = this.limits.now() - this.limits.ttlMs;
    for (const [runId, buffer] of this.runs) {
      if (
        buffer.publishedAt > lapsed &&
        this.totalChars <= this.limits.totalChars
      ) {
        break;
      }
      this.expire(runId);
    }
    if (this.runs.size === 0 && this.sweeper !== null) {
      clearInterval(this.sweeper);
      this.sweeper = null;
    }
  }

  erase(runIds: readonly string[]): Promise<number> {
    let erased = 0;
    for (const runId of runIds) if (this.expire(runId)) erased += 1;
    return Promise.resolve(erased);
  }

  /** Drops the run's buffer (TTL, a limit, erasure); whether it had one. */
  expire(runId: string): boolean {
    const buffer = this.runs.get(runId);
    if (buffer === undefined) return false;
    this.runs.delete(runId);
    this.totalChars -= buffer.chars;
    this.base = Math.max(this.base, buffer.first + buffer.deltas.length);
    return true;
  }

  read(runId: string): Promise<RetainedDeltas<F>> {
    if (this.failing !== null) return Promise.reject(this.failing);
    const buffer = this.runs.get(runId);
    return Promise.resolve({
      deltas: [...(buffer?.deltas ?? [])],
      cursor: String(
        buffer === undefined ? this.base : buffer.first + buffer.deltas.length,
      ),
    });
  }

  follow(
    runId: string,
    cursor: string,
    onDeltas: (deltas: F[]) => void,
    onError: (error: unknown) => void,
  ): LiveBusSubscription {
    // Told in the context it was registered in (the viewer's request), never in the poller's or publisher's.
    const told = bindOrgContext(onDeltas);
    const failed = bindOrgContext(onError);
    if (this.failing !== null) {
      const failure = this.failing;
      queueMicrotask(() => {
        failed(failure);
      });
      return { close: () => undefined };
    }
    const from = Number(cursor);
    const follower: Follower<F> = {
      next: Number.isInteger(from) && from > 0 ? from : 0,
      deliver: told,
    };
    const set = this.followers.get(runId) ?? new Set();
    set.add(follower);
    this.followers.set(runId, set);
    // The backlog arrives after follow returns, as a stream reader's first read does.
    queueMicrotask(() => {
      if (set.has(follower)) this.drain(runId, follower);
    });
    return {
      close: () => {
        set.delete(follower);
        if (set.size === 0 && this.followers.get(runId) === set) {
          this.followers.delete(runId);
        }
      },
    };
  }

  private drain(runId: string, follower: Follower<F>): void {
    const buffer = this.runs.get(runId);
    if (buffer === undefined) return;
    const start = Math.max(follower.next, buffer.first);
    const end = buffer.first + buffer.deltas.length;
    if (start >= end) return;
    follower.next = end;
    follower.deliver(
      buffer.deltas.slice(start - buffer.first, end - buffer.first),
    );
  }
}
