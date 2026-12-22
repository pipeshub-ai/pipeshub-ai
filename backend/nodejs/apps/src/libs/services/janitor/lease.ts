import { STATE_PREFIX, parseStored } from './state';
import type { JanitorKv } from './types';

/** Above a slow batch, below the gap a dead leader leaves; refreshed between batches. */
export const LEASE_TTL_MS = 600_000;

export const leaseKey = (task: string): string =>
  `${STATE_PREFIX}${task}/lease`;

export interface JanitorLease {
  tryAcquire(): Promise<boolean>;
  /** False once another holder has the lease or it lapsed: the tick stops at the next batch boundary. */
  refresh(): Promise<boolean>;
  release(): Promise<void>;
}

export type LeaseFactory = (task: string, owner: string) => JanitorLease;

export const nullLease: JanitorLease = {
  tryAcquire: () => Promise.resolve(true),
  refresh: () => Promise.resolve(true),
  release: async () => {},
};

interface Held {
  owner: string | null;
  expiresAt: number;
}

function readHeld(raw: string | null): Held | null {
  if (raw === null) return null;
  try {
    const v = parseStored(raw) as Partial<Held> | null;
    return {
      owner: typeof v?.owner === 'string' ? v.owner : null,
      expiresAt: typeof v?.expiresAt === 'number' ? v.expiresAt : 0,
    };
  } catch {
    return { owner: null, expiresAt: 0 };
  }
}

/**
 * A lease in the key-value store, taken and renewed by compare-and-set, so it works on every store type (etcd, Redis,
 * PostgreSQL) without a lock service of its own. Expiry is on the holders' clocks; the TTL is minutes, so replica
 * clock skew of seconds does not matter.
 */
export function kvLeaseFactory(
  kv: JanitorKv,
  opts: { ttlMs?: number; clock?: () => number } = {},
): LeaseFactory {
  const ttlMs = opts.ttlMs ?? LEASE_TTL_MS;
  const clock = opts.clock ?? Date.now;
  return (task, owner) => {
    const key = leaseKey(task);
    const write = (raw: string | null, value: Held): Promise<boolean> =>
      // secret-writes: not a configuration key (a janitor task's lease, plain text by the key registry, never a secret)
      kv.compareAndSet<string>(key, raw, JSON.stringify(value));
    return {
      async tryAcquire() {
        const raw = await kv.get<string>(key);
        const held = readHeld(raw);
        const now = clock();
        if (held && held.owner !== owner && held.expiresAt > now) return false;
        return write(raw, { owner, expiresAt: now + ttlMs });
      },
      async refresh() {
        const raw = await kv.get<string>(key);
        const held = readHeld(raw);
        const now = clock();
        if (!held || held.owner !== owner || held.expiresAt <= now)
          return false;
        return write(raw, { owner, expiresAt: now + ttlMs });
      },
      async release() {
        const raw = await kv.get<string>(key);
        if (readHeld(raw)?.owner !== owner) return;
        await write(raw, { owner: null, expiresAt: 0 });
      },
    };
  };
}
