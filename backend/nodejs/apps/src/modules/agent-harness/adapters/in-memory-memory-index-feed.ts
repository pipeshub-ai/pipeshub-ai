/* eslint-disable @typescript-eslint/require-await -- This deterministic adapter implements the asynchronous store port without I/O. */
import type { FeedPage, MemoryIndexFeed } from '../ports/memory-index-feed';

interface Partition {
  orgId: string;
  seq: number;
  floor: number;
  changed: Map<string, number>;
}

/** The reference `MemoryIndexFeed` (tests and single-process use). */
export class InMemoryMemoryIndexFeed implements MemoryIndexFeed {
  private readonly partitions = new Map<string, Partition>();

  private of(orgId: string, partitionKey: string): Partition {
    const key = `${orgId}\u0000${partitionKey}`;
    let p = this.partitions.get(key);
    if (p === undefined) {
      p = { orgId, seq: 0, floor: 0, changed: new Map() };
      this.partitions.set(key, p);
    }
    return p;
  }

  async mark(
    orgId: string,
    partitionKey: string,
    contentKeys: readonly string[],
  ): Promise<number> {
    const p = this.of(orgId, partitionKey);
    if (contentKeys.length === 0) return p.seq;
    p.seq += 1;
    for (const key of contentKeys) p.changed.set(key, p.seq);
    return p.seq;
  }

  async reset(orgId: string, partitionKey: string): Promise<number> {
    const p = this.of(orgId, partitionKey);
    p.seq += 1;
    p.floor = p.seq;
    p.changed.clear();
    return p.seq;
  }

  async seq(orgId: string, partitionKey: string): Promise<number> {
    return this.partitions.get(`${orgId}\u0000${partitionKey}`)?.seq ?? 0;
  }

  async since(
    orgId: string,
    partitionKey: string,
    after: number,
    limit: number,
  ): Promise<FeedPage | null> {
    const p = this.partitions.get(`${orgId}\u0000${partitionKey}`);
    const seq = p?.seq ?? 0;
    if (after < (p?.floor ?? 0) || after > seq) return null;
    const contentKeys = [...(p?.changed ?? new Map<string, number>())]
      .filter(([, at]) => at > after && at <= seq)
      .map(([key]) => key)
      .sort();
    return contentKeys.length > limit ? null : { seq, contentKeys };
  }

  async orgs(): Promise<string[]> {
    return [
      ...new Set([...this.partitions.values()].map((p) => p.orgId)),
    ].sort();
  }

  async eraseOrg(orgId: string): Promise<number> {
    let n = 0;
    for (const [key, p] of this.partitions)
      if (p.orgId === orgId) {
        n += p.changed.size + 1;
        this.partitions.delete(key);
      }
    return n;
  }
}
