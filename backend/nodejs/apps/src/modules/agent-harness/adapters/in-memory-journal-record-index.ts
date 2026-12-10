/* eslint-disable @typescript-eslint/require-await -- This deterministic adapter implements the asynchronous store port without I/O. */
import type { SealedContent } from '../domain/data-protection';
import type { PayloadRef } from '../domain/journal';
import type {
  JournalRecordIndex,
  JournalRecordRef,
  StoredEventContent,
} from '../ports/journal-record-index';
import type {
  InMemoryJournalStore,
  InMemoryPayloadStore,
} from './in-memory-journal-store';

const keyOf = (orgId: string, ref: JournalRecordRef): string =>
  JSON.stringify([orgId, ref.recordId, ref.streamId, ref.runId]);

/**
 * The journal's record index over the in-memory journal and payload stores. Every stream is indexed from its first
 * append unless a test says it was begun before the index (`beganBeforeIndex`).
 */
export class InMemoryJournalRecordIndex implements JournalRecordIndex {
  readonly refs = new Map<string, { orgId: string } & JournalRecordRef>();
  private readonly unindexed = new Set<string>();

  constructor(
    private readonly journal: InMemoryJournalStore,
    private readonly payloads: InMemoryPayloadStore,
  ) {}

  beganBeforeIndex(orgId: string, streamId: string): void {
    this.unindexed.add(JSON.stringify([orgId, streamId]));
  }

  async record(
    orgId: string,
    refs: readonly JournalRecordRef[],
  ): Promise<void> {
    for (const ref of refs) {
      const key = keyOf(orgId, ref);
      const held = this.refs.get(key);
      this.refs.set(key, {
        orgId,
        ...ref,
        seq: Math.max(ref.seq, held?.seq ?? 0),
      });
    }
  }

  async find(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<JournalRecordRef[]> {
    const wanted = new Set(recordIds);
    return [...this.refs.values()]
      .filter((ref) => ref.orgId === orgId && wanted.has(ref.recordId))
      .map(({ orgId: _org, ...ref }) => ref);
  }

  async forget(
    orgId: string,
    streamId: string,
    recordIds: readonly string[],
    throughSeq: number,
  ): Promise<void> {
    for (const recordId of recordIds) {
      for (const [key, ref] of this.refs) {
        if (
          ref.orgId === orgId &&
          ref.streamId === streamId &&
          ref.recordId === recordId &&
          ref.seq <= throughSeq
        )
          this.refs.delete(key);
      }
    }
  }

  async recordIdsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<{ recordIds: string[]; next: string | null }> {
    const rows = [...this.refs.values()]
      .filter(
        (ref) =>
          ref.orgId === orgId && (after === null || ref.recordId > after),
      )
      .sort((a, b) =>
        a.recordId < b.recordId ? -1 : a.recordId > b.recordId ? 1 : 0,
      )
      .slice(0, limit);
    const last = rows[rows.length - 1]?.recordId;
    return {
      recordIds: [...new Set(rows.map((r) => r.recordId))],
      next: rows.length === limit && last !== undefined ? last : null,
    };
  }

  async unindexedStreams(orgId: string, limit: number): Promise<string[]> {
    return this.journal
      .streamsOf(orgId)
      .filter((streamId) =>
        this.unindexed.has(JSON.stringify([orgId, streamId])),
      )
      .slice(0, limit);
  }

  async markIndexed(orgId: string, streamId: string): Promise<void> {
    this.unindexed.delete(JSON.stringify([orgId, streamId]));
  }

  async rewrite(
    _tx: unknown,
    orgId: string,
    event: { streamId: string; seq: number },
    was: StoredEventContent,
    next: { sealed: SealedContent } | { payloadRef: PayloadRef },
  ): Promise<boolean> {
    return this.journal.replaceContent(orgId, event, was, next);
  }

  async markRewritten(
    orgId: string,
    runId: string,
    fromSeq: number,
  ): Promise<void> {
    this.journal.bumpRevision(orgId, runId, fromSeq);
  }

  async dropPayloads(
    _tx: unknown,
    orgId: string,
    refs: readonly string[],
  ): Promise<void> {
    this.payloads.delete(orgId, refs);
  }
}
