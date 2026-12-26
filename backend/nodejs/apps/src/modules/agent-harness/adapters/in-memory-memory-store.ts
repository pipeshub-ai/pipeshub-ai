/* eslint-disable @typescript-eslint/require-await -- This deterministic adapter implements the asynchronous store port without I/O. */
import {
  citingLimit,
  CorrectionPrecondition,
  correctionPreconditionOf,
  definedOf,
  isCurrent,
  MemoryCitation,
  MemoryEntry,
  meetsHeld,
  MemoryPrecondition,
  MemoryStatus,
  newestFirst,
  preconditionOf,
} from '../domain/memory';
import type { MemoryTombstone } from '../domain/memory-tombstones';
import {
  CitingPage,
  MemoryChange,
  MemoryDeletePrecondition,
  MemoryEraser,
  MemoryFilter,
  MemoryStore,
  PendingRun,
  PendingRunsOptions,
  ReplacedMemory,
} from '../ports/memory-store';

const key = (orgId: string, memoryId: string): string =>
  `${orgId}\u0000${memoryId}`;

const copy = (entry: MemoryEntry): MemoryEntry => structuredClone(entry);

/** The reference `MemoryStore` (tests and single-process use). */
export class InMemoryMemoryStore implements MemoryStore, MemoryEraser {
  private readonly entries = new Map<string, MemoryEntry>();
  private readonly tombstones = new Map<string, MemoryTombstone>();

  async bury(tombstone: MemoryTombstone): Promise<void> {
    const id = key(tombstone.orgId, tombstone.tombstoneId);
    const held = this.tombstones.get(id);
    this.tombstones.set(
      id,
      held === undefined
        ? { ...tombstone }
        : {
            ...held,
            memoryIds: [
              ...new Set([...held.memoryIds, ...tombstone.memoryIds]),
            ],
          },
    );
  }

  async buried(
    orgId: string,
    tombstoneIds: readonly string[],
  ): Promise<Set<string>> {
    return new Set(
      tombstoneIds.filter((id) => this.tombstones.has(key(orgId, id))),
    );
  }

  async unbury(
    orgId: string,
    tombstoneId: string,
    keep?: { buriedBy: string },
  ): Promise<void> {
    const id = key(orgId, tombstoneId);
    if (
      keep !== undefined &&
      this.tombstones.get(id)?.memoryIds.includes(keep.buriedBy) === true
    ) {
      return;
    }
    this.tombstones.delete(id);
  }

  async withdrawBury(
    orgId: string,
    tombstoneId: string,
    memoryId: string,
  ): Promise<void> {
    const id = key(orgId, tombstoneId);
    const tombstone = this.tombstones.get(id);
    if (tombstone === undefined) return;
    const memoryIds = tombstone.memoryIds.filter((m) => m !== memoryId);
    if (memoryIds.length === 0) this.tombstones.delete(id);
    else this.tombstones.set(id, { ...tombstone, memoryIds });
  }

  private eraseTombstones(matches: (t: MemoryTombstone) => boolean): void {
    for (const [id, tombstone] of this.tombstones) {
      if (matches(tombstone)) this.tombstones.delete(id);
    }
  }

  async propose(
    entry: MemoryEntry,
  ): Promise<{ memory: MemoryEntry; created: boolean }> {
    const stored = this.entries.get(key(entry.orgId, entry.memoryId));
    if (stored !== undefined) return { memory: copy(stored), created: false };
    this.entries.set(key(entry.orgId, entry.memoryId), copy(entry));
    return { memory: copy(entry), created: true };
  }

  async get(orgId: string, memoryId: string): Promise<MemoryEntry | null> {
    const stored = this.entries.get(key(orgId, memoryId));
    return stored === undefined ? null : copy(stored);
  }

  async byIds(
    orgId: string,
    memoryIds: readonly string[],
  ): Promise<MemoryEntry[]> {
    return [...new Set(memoryIds)].flatMap((memoryId) => {
      const stored = this.entries.get(key(orgId, memoryId));
      return stored === undefined ? [] : [copy(stored)];
    });
  }

  async citing(
    orgId: string,
    recordId: string,
    page: CitingPage,
  ): Promise<MemoryEntry[]> {
    return [...this.entries.values()]
      .filter(
        (entry) =>
          entry.orgId === orgId &&
          (page.after === undefined || entry.memoryId > page.after) &&
          (entry.citations ?? []).some((c) => c.recordId === recordId),
      )
      .sort((a, b) =>
        a.memoryId < b.memoryId ? -1 : a.memoryId > b.memoryId ? 1 : 0,
      )
      .slice(0, citingLimit(page.limit))
      .map(copy);
  }

  async citationsByIds(
    orgId: string,
    citationIds: readonly string[],
  ): Promise<MemoryCitation[]> {
    const wanted = new Set(citationIds);
    const found = new Map<string, MemoryCitation>();
    for (const entry of this.entries.values()) {
      if (entry.orgId !== orgId) continue;
      for (const citation of entry.citations ?? []) {
        if (wanted.has(citation.citationId) && !found.has(citation.citationId))
          found.set(citation.citationId, structuredClone(citation));
      }
    }
    return [...found.values()];
  }

  async list(orgId: string, filter: MemoryFilter): Promise<MemoryEntry[]> {
    return [...this.entries.values()]
      .filter(
        (entry) =>
          entry.orgId === orgId &&
          (filter.ownerId === undefined || entry.ownerId === filter.ownerId) &&
          (filter.agentKey === undefined ||
            entry.agentKey === filter.agentKey) &&
          (filter.runId === undefined || entry.runId === filter.runId) &&
          (filter.scopes === undefined ||
            filter.scopes.includes(entry.scope)) &&
          (filter.statuses === undefined ||
            filter.statuses.includes(entry.status)) &&
          (filter.current !== true || isCurrent(entry)) &&
          (filter.fromNothing !== true ||
            (entry.label?.complete === true &&
              entry.label.sources.length === 0 &&
              entry.unnamedReads === false)) &&
          (filter.sessionOf === undefined ||
            entry.scope !== 'session' ||
            (filter.sessionOf !== null &&
              entry.sessionId === filter.sessionOf)) &&
          (filter.after === undefined ||
            entry.createdAt < filter.after.createdAt ||
            (entry.createdAt === filter.after.createdAt &&
              entry.memoryId > filter.after.memoryId)),
      )
      .sort(newestFirst)
      .slice(0, filter.limit)
      .map(copy);
  }

  async update(
    orgId: string,
    memoryId: string,
    change: MemoryChange,
    expected?: MemoryEntry['status'] | MemoryPrecondition,
  ): Promise<MemoryEntry | null> {
    const stored = this.entries.get(key(orgId, memoryId));
    if (stored === undefined) return null;
    const { status, current, held } = preconditionOf(expected);
    if (status !== undefined && stored.status !== status) return null;
    if (current === true && !isCurrent(stored)) return null;
    if (!meetsHeld(stored, held)) return null;
    const updated: MemoryEntry = {
      ...stored,
      ...definedOf(change),
    };
    this.entries.set(key(orgId, memoryId), copy(updated));
    return copy(updated);
  }

  async updateCorrection(
    orgId: string,
    memoryId: string,
    change: MemoryChange,
    expected: MemoryStatus | CorrectionPrecondition,
    replaced: ReplacedMemory,
  ): Promise<MemoryEntry | 'replaced_changed' | null> {
    const stored = this.entries.get(key(orgId, memoryId));
    const { status, held } = correctionPreconditionOf(expected);
    if (stored?.status !== status || !isCurrent(stored)) return null;
    if (!meetsHeld(stored, held)) return null;
    const old = this.entries.get(key(orgId, replaced.memoryId));
    const moves = replaced.retire
      ? old?.status === (replaced.status ?? 'accepted') && isCurrent(old)
      : old?.supersededBy === memoryId;
    if (replaced.retire && !moves) return 'replaced_changed';
    const updated = { ...stored, ...definedOf(change) };
    this.entries.set(key(orgId, memoryId), copy(updated));
    if (old !== undefined && moves) {
      this.entries.set(key(orgId, replaced.memoryId), {
        ...old,
        supersededBy: replaced.retire ? memoryId : null,
        updatedAt: change.updatedAt,
      });
    }
    return copy(updated);
  }

  async delete(
    orgId: string,
    memoryId: string,
    expected: MemoryDeletePrecondition = {},
  ): Promise<boolean> {
    const stored = this.entries.get(key(orgId, memoryId));
    if (stored === undefined) return false;
    const { content = stored.content, statuses = [stored.status] } = expected;
    if (stored.content !== content || !statuses.includes(stored.status)) {
      return false;
    }
    this.entries.delete(key(orgId, memoryId));
    this.eraseSuperseded(orgId, [memoryId]);
    return true;
  }

  async eraseSession(orgId: string, sessionId: string): Promise<number> {
    this.eraseTombstones((t) => t.orgId === orgId && t.sessionId === sessionId);
    return this.erase(
      (entry) => entry.orgId === orgId && entry.sessionId === sessionId,
    );
  }

  async pendingRuns(
    before: number,
    limit: number,
    options: PendingRunsOptions = {},
  ): Promise<PendingRun[]> {
    const skip = new Set(options.skipOrgs ?? []);
    const skipRuns = new Set(
      (options.skipRuns ?? []).map((run) => key(run.orgId, run.runId)),
    );
    const skipOwners = new Set(
      (options.skipOwners ?? []).map((who) => key(who.orgId, who.ownerId)),
    );
    const first = new Map<string, { run: PendingRun; createdAt: number }>();
    for (const entry of this.entries.values()) {
      if (
        entry.status !== 'pending' ||
        entry.runId === null ||
        entry.createdAt >= before ||
        skip.has(entry.orgId) ||
        skipRuns.has(key(entry.orgId, entry.runId)) ||
        skipOwners.has(key(entry.orgId, entry.ownerId))
      ) {
        continue;
      }
      const runKey = key(entry.orgId, entry.runId);
      const seen = first.get(runKey);
      if (seen === undefined || entry.createdAt < seen.createdAt) {
        first.set(runKey, {
          run: { orgId: entry.orgId, runId: entry.runId },
          createdAt: entry.createdAt,
        });
      }
    }
    const perOrg = new Map<string, number>();
    return [...first.values()]
      .sort((a, b) =>
        a.createdAt !== b.createdAt
          ? a.createdAt - b.createdAt
          : `${a.run.orgId}\u0000${a.run.runId}`.localeCompare(
              `${b.run.orgId}\u0000${b.run.runId}`,
            ),
      )
      .filter(({ run }) => {
        if (options.perOrg === undefined) return true;
        const taken = perOrg.get(run.orgId) ?? 0;
        perOrg.set(run.orgId, taken + 1);
        return taken < (options.perOrg ?? 0);
      })
      .slice(0, limit)
      .map(({ run }) => run);
  }

  async eraseUser(orgId: string, userId: string): Promise<number> {
    this.eraseTombstones((t) => t.orgId === orgId && t.ownerId === userId);
    return this.erase(
      (entry) => entry.orgId === orgId && entry.ownerId === userId,
    );
  }

  async eraseOrg(orgId: string): Promise<number> {
    this.eraseTombstones((t) => t.orgId === orgId);
    return this.erase((entry) => entry.orgId === orgId);
  }

  async eraseAgent(orgId: string, agentKey: string): Promise<number> {
    return this.erase(
      (entry) =>
        entry.orgId === orgId &&
        entry.scope === 'agent' &&
        entry.agentKey === agentKey,
    );
  }

  private erase(matches: (entry: MemoryEntry) => boolean): number {
    const erased = new Map<string, string[]>();
    for (const [id, entry] of this.entries) {
      if (matches(entry)) {
        this.entries.delete(id);
        erased.set(entry.orgId, [
          ...(erased.get(entry.orgId) ?? []),
          entry.memoryId,
        ]);
      }
    }
    let count = 0;
    for (const [orgId, ids] of erased) {
      count += ids.length + this.eraseSuperseded(orgId, ids);
    }
    return count;
  }

  /** The memories `memoryIds` superseded, transitively (FIX-R2 C2); answers how many went. */
  private eraseSuperseded(orgId: string, memoryIds: readonly string[]): number {
    let count = 0;
    let gone = new Set(memoryIds);
    while (gone.size > 0) {
      const next = new Set<string>();
      for (const [id, entry] of this.entries) {
        if (entry.orgId === orgId && gone.has(entry.supersededBy ?? '')) {
          this.entries.delete(id);
          next.add(entry.memoryId);
        }
      }
      count += next.size;
      gone = next;
    }
    return count;
  }
}
