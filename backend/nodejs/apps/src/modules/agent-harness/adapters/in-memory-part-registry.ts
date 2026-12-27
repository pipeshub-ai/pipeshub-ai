/* eslint-disable @typescript-eslint/require-await -- This deterministic adapter implements the asynchronous store port without I/O. */
import type {
  PartContent,
  PartRegistration,
  PartRow,
} from '../domain/memory-parts';
import { holderCurrent, partitionKeyOf } from '../domain/memory-parts';
import type {
  PartChangeMarks,
  PartRegistry,
  StoredHolder,
} from '../ports/part-registry';

const k = (...parts: string[]): string => parts.join('\u0000');

/** The reference `PartRegistry` (tests and single-process use). */
export class InMemoryPartRegistry implements PartRegistry {
  private readonly parts = new Map<
    string,
    PartContent & { orgId: string; partVersionId: string; registeredAt: number }
  >();
  private readonly holders = new Map<
    string,
    StoredHolder & { orgId: string }
  >();

  constructor(
    private readonly now: () => number = Date.now,
    private readonly marks?: PartChangeMarks,
  ) {}

  private async mark(
    orgId: string,
    before: readonly StoredHolder[],
    after: readonly StoredHolder[],
  ): Promise<void> {
    if (before.length + after.length > 0)
      await this.marks?.changed(orgId, before, after);
  }

  async putHolders(
    orgId: string,
    items: readonly PartRegistration[],
    _known?: readonly StoredHolder[],
  ): Promise<void> {
    const before: StoredHolder[] = [];
    const after: StoredHolder[] = [];
    for (const { part, holder } of items) {
      const hk = k(orgId, holder.sessionId, holder.messageId);
      const stored = this.holders.get(hk);
      if (stored !== undefined && holderCurrent(stored, { part, holder }))
        continue;
      if (stored !== undefined && stored.contentRev > holder.contentRev)
        continue;
      const pk = k(orgId, part.contentKey);
      if (!this.parts.has(pk)) {
        this.parts.set(pk, {
          ...structuredClone(part),
          orgId,
          partVersionId: holder.partVersionId,
          registeredAt: this.now(),
        });
      }
      this.holders.set(hk, { ...holder, contentKey: part.contentKey, orgId });
      if (stored !== undefined) before.push(stored);
      after.push({ ...holder, contentKey: part.contentKey });
      if (stored !== undefined && stored.contentKey !== part.contentKey) {
        this.dropIfEmpty(orgId, stored.contentKey);
      }
    }
    await this.mark(orgId, before, after);
  }

  async removeHolders(
    orgId: string,
    sessionId: string,
    messageIds?: readonly string[],
  ): Promise<number> {
    const only = messageIds === undefined ? null : new Set(messageIds);
    const left = new Set<string>();
    const removed: StoredHolder[] = [];
    for (const [hk, h] of this.holders) {
      if (h.orgId !== orgId || h.sessionId !== sessionId) continue;
      if (only !== null && !only.has(h.messageId)) continue;
      this.holders.delete(hk);
      left.add(h.contentKey);
      removed.push(h);
    }
    for (const key of left) this.dropIfEmpty(orgId, key);
    await this.mark(orgId, removed, []);
    return removed.length;
  }

  async setSessionState(
    orgId: string,
    sessionId: string,
    state: {
      suspended: boolean;
      projectId: string | null;
      agentKey: string | null;
    },
  ): Promise<number> {
    let n = 0;
    const before: StoredHolder[] = [];
    const after: StoredHolder[] = [];
    for (const h of this.holders.values()) {
      if (h.orgId !== orgId || h.sessionId !== sessionId) continue;
      if (
        h.suspended === state.suspended &&
        h.projectId === state.projectId &&
        h.agentKey === state.agentKey
      )
        continue;
      before.push({ ...h });
      Object.assign(h, state);
      after.push({ ...h });
      n += 1;
    }
    await this.mark(orgId, before, after);
    return n;
  }

  async holdersOfSession(
    orgId: string,
    sessionId: string,
  ): Promise<StoredHolder[]> {
    return [...this.holders.values()]
      .filter((h) => h.orgId === orgId && h.sessionId === sessionId)
      .sort((a, b) => a.messageId.localeCompare(b.messageId))
      .map(({ orgId: _o, ...h }) => ({ ...h }));
  }

  async holdersOfSessions(
    orgId: string,
    sessionIds: readonly string[],
  ): Promise<StoredHolder[]> {
    const ids = new Set(sessionIds);
    return [...this.holders.values()]
      .filter((h) => h.orgId === orgId && ids.has(h.sessionId))
      .sort(
        (a, b) =>
          a.sessionId.localeCompare(b.sessionId) ||
          a.messageId.localeCompare(b.messageId),
      )
      .map(({ orgId: _o, ...h }) => ({ ...h }));
  }

  async byContentKeys(
    orgId: string,
    contentKeys: readonly string[],
  ): Promise<PartRow[]> {
    const rows: PartRow[] = [];
    for (const key of [...new Set(contentKeys)].sort()) {
      const part = this.parts.get(k(orgId, key));
      if (part === undefined) continue;
      const holders = [...this.holders.values()]
        .filter((h) => h.orgId === orgId && h.contentKey === key)
        .sort(
          (a, b) =>
            a.sessionId.localeCompare(b.sessionId) ||
            a.messageId.localeCompare(b.messageId),
        )
        .map(({ orgId: _o, contentKey: _c, ...h }) => ({ ...h }));
      rows.push({
        ...structuredClone(part),
        holders,
        suspended: holders.length > 0 && holders.every((h) => h.suspended),
      });
    }
    return rows;
  }

  async sessionsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<string[]> {
    return [
      ...new Set(
        [...this.holders.values()]
          .filter((h) => h.orgId === orgId)
          .map((h) => h.sessionId),
      ),
    ]
      .sort()
      .filter((s) => after === null || s > after)
      .slice(0, limit);
  }

  async ping(): Promise<void> {}

  async contentKeysOf(
    orgId: string,
    partitionKey: string,
    after: string | null,
    limit: number,
  ): Promise<string[]> {
    return [...this.parts.values()]
      .filter(
        (p) =>
          p.orgId === orgId &&
          p.partitionKey === partitionKey &&
          (after === null || p.contentKey > after),
      )
      .map((p) => p.contentKey)
      .sort()
      .slice(0, Math.max(limit, 1));
  }

  async partitionsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<string[]> {
    return [
      ...new Set(
        [...this.parts.values()]
          .filter((p) => p.orgId === orgId)
          .map((p) => p.partitionKey),
      ),
    ]
      .filter((key) => after === null || key > after)
      .sort()
      .slice(0, Math.max(limit, 1));
  }

  async orgs(): Promise<string[]> {
    return [
      ...new Set([
        ...[...this.parts.values()].map((p) => p.orgId),
        ...[...this.holders.values()].map((h) => h.orgId),
      ]),
    ].sort();
  }

  async counts(orgId: string): Promise<{ parts: number; holders: number }> {
    return {
      parts: [...this.parts.values()].filter((p) => p.orgId === orgId).length,
      holders: [...this.holders.values()].filter((h) => h.orgId === orgId)
        .length,
    };
  }

  async repairOrphans(
    orgId: string,
  ): Promise<{ parts: number; holders: number }> {
    let parts = 0;
    for (const p of [...this.parts.values()]) {
      if (p.orgId !== orgId) continue;
      const before = this.parts.size;
      this.dropIfEmpty(orgId, p.contentKey);
      parts += before - this.parts.size;
    }
    let holders = 0;
    for (const [hk, h] of this.holders) {
      if (h.orgId === orgId && !this.parts.has(k(orgId, h.contentKey))) {
        this.holders.delete(hk);
        holders += 1;
      }
    }
    return { parts, holders };
  }

  async eraseAuthor(orgId: string, authorId: string): Promise<number> {
    const n = this.erase(orgId, (p) => p.authorId === authorId);
    await this.marks?.erased(orgId, partitionKeyOf(authorId));
    return n;
  }

  async eraseOrg(orgId: string): Promise<number> {
    return this.erase(orgId, () => true);
  }

  private erase(orgId: string, which: (p: PartContent) => boolean): number {
    let n = 0;
    for (const [pk, p] of this.parts) {
      if (p.orgId !== orgId || !which(p)) continue;
      this.parts.delete(pk);
      n += 1;
      for (const [hk, h] of this.holders) {
        if (h.orgId === orgId && h.contentKey === p.contentKey)
          this.holders.delete(hk);
      }
    }
    return n;
  }

  private dropIfEmpty(orgId: string, contentKey: string): void {
    for (const h of this.holders.values()) {
      if (h.orgId === orgId && h.contentKey === contentKey) return;
    }
    this.parts.delete(k(orgId, contentKey));
  }
}
