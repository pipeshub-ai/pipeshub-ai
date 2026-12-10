import { createHash } from 'node:crypto';
import { canonicalJsonBytes } from '../contracts/canonical-json';
import { ConflictError } from '../../../libs/errors/http.errors';
import { SealedContentError } from '../domain/errors';
import {
  JournalEvent,
  journalPayloadSealContext,
  journalSealContext,
} from '../domain/journal';
import {
  journalRecordIds,
  RECORD_NAMING_EVENTS,
  redactEventData,
  TOOL_RESULT_EVENTS,
} from '../domain/journal-record-redaction';
import type { JournalAppendRecorder } from '../ports/journal-append-recorder';
import type {
  JournalRecordIndex,
  JournalRecordRef,
  StoredEventContent,
} from '../ports/journal-record-index';
import type { JournalStore } from '../ports/journal-store';
import type { PayloadReferences, PayloadStore } from '../ports/payload-store';
import type { EnvelopeCipher } from './envelope-cipher';
import { payloadsWithin } from './payloads-within';

/** A run that journaled one of these appends nothing more (`TERMINAL_EVENTS` of the stream service). */
const RUN_ENDED: ReadonlySet<string> = new Set([
  'run.completed',
  'run.cancelled',
  'run.failed',
  'run.quarantined',
]);

/** Events read per page of a stream. */
const STREAM_PAGE = 500;
/** Tries at one event that another redaction rewrote between the read and the write. */
const REWRITE_ATTEMPTS = 3;
/** Most streams one backfill call indexes. */
export const INDEX_STREAMS_MAX = 50;

const sha256 = (bytes: Buffer): string =>
  `sha256:${createHash('sha256').update(bytes).digest('hex')}`;

/** Writes each append's record ids to the journal's record index, in the append's transaction. */
export function recordIndexRecorder<Tx>(
  index: Pick<JournalRecordIndex<Tx>, 'record'>,
): JournalAppendRecorder<Tx> {
  return {
    name: 'recordIds',
    take: (type, data) => {
      const ids = journalRecordIds(type, data);
      return ids.length > 0 ? ids : null;
    },
    record: async (tx, appended, taken) => {
      // The last event of the batch that names each record: a redaction keeps a ref named after what it read.
      const seqs = new Map<string, number>();
      taken.forEach((item, index) => {
        if (!Array.isArray(item)) return;
        for (const id of item)
          if (typeof id === 'string') seqs.set(id, appended.firstSeq + index);
      });
      await index.record(
        appended.orgId,
        [...seqs].map(([recordId, seq]) => ({
          recordId,
          sessionId: appended.sessionId,
          streamId: appended.streamId,
          runId: appended.runId ?? '',
          seq,
        })),
        tx,
      );
    },
  };
}

export interface JournalRecordRedactionDependencies<Tx> {
  index: JournalRecordIndex<Tx>;
  /** The stored journal, below the sealing store: events as kept, content sealed. */
  journal: Pick<JournalStore<Tx>, 'readStream'>;
  cipher: EnvelopeCipher;
  payloads: PayloadStore & Partial<PayloadReferences<Tx>>;
  transaction: <T>(work: (tx: Tx) => Promise<T>) => Promise<T>;
  /** Told the runs whose events it rewrote, so a reader holding them in memory reads them again. */
  rewritten?: (orgId: string, runIds: readonly string[]) => void;
}

const sameContent = (a: JournalEvent, b: JournalEvent): boolean =>
  a.sealed?.ct === b.sealed?.ct && a.payloadRef?.hash === b.payloadRef?.hash;

/** A rewrite found the event changed since it was read; the transaction is rolled back and the event read again. */
class EventChangedError extends Error {}

/**
 * A deleted record's text leaves the journal (`domain/journal-record-redaction.ts`): the events its record index
 * names are opened, rewritten without it and sealed again under the same envelope; a claim-checked event gets a new
 * payload, and the payloads the rewrite no longer names are deleted in the same transaction. The index rows go last,
 * and only those named by events this call read: a ref an append wrote meanwhile stays, so a call that stopped part way
 * or raced a worker is found again by a retry or the deleted-record sweep. Idempotent.
 */
export class JournalRecordRedaction<Tx> {
  constructor(private readonly deps: JournalRecordRedactionDependencies<Tx>) {}

  /** How many events it rewrote. */
  async redact(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<{ events: number }> {
    const ids = [
      ...new Set(recordIds.filter((id) => typeof id === 'string' && id !== '')),
    ];
    if (ids.length === 0) return { events: 0 };
    const streams = new Map<
      string,
      { deleted: Set<string>; runs: Set<string>; refs: JournalRecordRef[] }
    >();
    for (const ref of await this.deps.index.find(orgId, ids)) {
      const stream = streams.get(ref.streamId) ?? {
        deleted: new Set(),
        runs: new Set(),
        refs: [],
      };
      stream.deleted.add(ref.recordId);
      stream.runs.add(ref.runId);
      stream.refs.push(ref);
      streams.set(ref.streamId, stream);
    }
    let events = 0;
    const rewrittenRuns = new Set<string>();
    try {
      for (const [streamId, { deleted, runs, refs }] of streams) {
        /**
         * Each run's first event this call or an earlier one that stopped may have rewritten: its readers are told
         * even when this call finds the rewrite done already.
         */
        const rewrittenFrom = new Map<string, number>();
        const ended = new Set<string>();
        let through: number;
        try {
          through = await this.eachEvent(orgId, streamId, async (event) => {
            if (RUN_ENDED.has(event.type) && event.runId !== undefined)
              ended.add(event.runId);
            const naming = RECORD_NAMING_EVENTS.has(event.type);
            const inScope = runs.has(event.runId ?? '');
            if (!naming && !(inScope && TOOL_RESULT_EVENTS.has(event.type)))
              return;
            const rewritten = await this.rewrite(event, deleted, inScope);
            if (rewritten) events += 1;
            if (
              event.runId !== undefined &&
              !rewrittenFrom.has(event.runId) &&
              (rewritten || inScope)
            )
              rewrittenFrom.set(event.runId, event.seq);
          });
        } finally {
          // Before the refs go, and when the scan failed part way too: what committed is told to every reader.
          for (const [runId, fromSeq] of rewrittenFrom) {
            await this.deps.index.markRewritten(orgId, runId, fromSeq);
            rewrittenRuns.add(runId);
          }
        }
        // Only the refs found before the scan, of runs that have ended: a run still going may journal more of the
        // record's text (a tool result names no record), so its ref stays for the next call or the sweep.
        await this.deps.index.forget(
          orgId,
          streamId,
          refs.filter((ref) => ref.runId === '' || ended.has(ref.runId)),
          through,
        );
      }
    } finally {
      // Rewrites that committed are told even when a later stream failed.
      if (rewrittenRuns.size > 0)
        this.deps.rewritten?.(orgId, [...rewrittenRuns]);
    }
    return { events };
  }

  /** Record ids the index names, a page after `after`. */
  recordIds(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<{ recordIds: string[]; next: string | null }> {
    return this.deps.index.recordIdsAfter(orgId, after, limit);
  }

  /**
   * Indexes up to `limit` streams begun before the record index; the record ids it found, and whether more such
   * streams wait.
   */
  async indexOlderStreams(
    orgId: string,
    limit: number,
  ): Promise<{ recordIds: string[]; more: boolean }> {
    const streams = await this.deps.index.unindexedStreams(orgId, limit + 1);
    const found = new Set<string>();
    for (const streamId of streams.slice(0, limit)) {
      const refs: JournalRecordRef[] = [];
      await this.eachEvent(orgId, streamId, async (event) => {
        if (!RECORD_NAMING_EVENTS.has(event.type)) return;
        const data = await this.open(event);
        for (const recordId of journalRecordIds(event.type, data)) {
          found.add(recordId);
          refs.push({
            recordId,
            sessionId: event.sessionId,
            streamId,
            runId: event.runId ?? '',
            seq: event.seq,
          });
        }
      });
      await this.deps.index.record(orgId, refs);
      await this.deps.index.markIndexed(orgId, streamId);
    }
    return { recordIds: [...found].sort(), more: streams.length > limit };
  }

  /** Visits the stream's events; the seq of the last one read. */
  private async eachEvent(
    orgId: string,
    streamId: string,
    visit: (event: JournalEvent) => Promise<void>,
  ): Promise<number> {
    let after = 0;
    for (;;) {
      const page = await this.deps.journal.readStream(
        orgId,
        streamId,
        after,
        STREAM_PAGE,
      );
      for (const event of page) if (event.erased !== true) await visit(event);
      after = page[page.length - 1]?.seq ?? after;
      if (page.length < STREAM_PAGE) return after;
    }
  }

  /** Whether it rewrote the event; raises when other writers kept changing it, so the caller is retried. */
  private async rewrite(
    read: JournalEvent,
    deleted: ReadonlySet<string>,
    inScope: boolean,
  ): Promise<boolean> {
    let event: JournalEvent = read;
    for (let attempt = 0; attempt < REWRITE_ATTEMPTS; attempt++) {
      const data = await this.open(event);
      if (data === null) {
        // A payload gone may be one another redaction replaced since this read: what the event names now decides.
        const now = await this.reread(event);
        if (now === undefined || sameContent(now, event)) return false;
        event = now;
        continue;
      }
      const next = redactEventData(event.type, data, deleted, inScope);
      if (next === null) return false;
      const current: JournalEvent = event;
      const written = await this.deps
        .transaction(async (tx) => {
          const content = await this.seal(
            current,
            canonicalJsonBytes(next.data),
            tx,
          );
          // A failed compare rolls the transaction back, so the payload this attempt stored goes with it.
          if (
            !(await this.deps.index.rewrite(
              tx,
              current.orgId,
              current,
              content.was,
              content.next,
            ))
          )
            throw new EventChangedError();
          await this.deps.index.dropPayloads(tx, current.orgId, [
            ...next.droppedRefs,
            ...(current.payloadRef !== undefined
              ? [current.payloadRef.ref]
              : []),
          ]);
          return true;
        })
        .catch((error: unknown) => {
          if (error instanceof EventChangedError) return false;
          throw error;
        });
      if (written) return true;
      // Another redaction rewrote it, or the session was erased: read it again.
      const again = await this.reread(current);
      if (again === undefined) return false;
      event = again;
    }
    // Its index refs stay: a later call finds the event again.
    throw new ConflictError(
      'A journal event changed while a deleted record was being removed from it. Try again.',
    );
  }

  /** The event as stored now; undefined once it is a tombstone. */
  private async reread(event: JournalEvent): Promise<JournalEvent | undefined> {
    const [now] = await this.deps.journal.readStream(
      event.orgId,
      event.streamId,
      event.seq - 1,
      1,
    );
    return now?.seq === event.seq && now.erased !== true ? now : undefined;
  }

  private async seal(
    event: JournalEvent,
    bytes: Buffer,
    tx: Tx,
  ): Promise<{
    was: StoredEventContent;
    next: Parameters<JournalRecordIndex<Tx>['rewrite']>[4];
  }> {
    const { cipher, payloads } = this.deps;
    if (event.payloadRef !== undefined) {
      const sealed = await cipher.sealBlob(
        event.orgId,
        'journal.payload',
        journalPayloadSealContext(event, event.type),
        bytes,
      );
      const hash = sha256(sealed);
      const ref = await payloadsWithin(payloads, tx).put(
        event.orgId,
        hash,
        sealed,
        {
          sessionId: event.sessionId,
          ...(event.runId !== undefined ? { runId: event.runId } : {}),
        },
      );
      await payloads.markReferenced?.(event.orgId, [ref], tx);
      return {
        was: { payloadHash: event.payloadRef.hash },
        next: { payloadRef: { ref, hash, size: sealed.length } },
      };
    }
    const sealed = await cipher.seal(
      event.orgId,
      'journal.data',
      journalSealContext(event, event.type),
      bytes,
    );
    return { was: { ct: event.sealed?.ct ?? '' }, next: { sealed } };
  }

  /**
   * The event's data, or null when nothing of it can be read any more: a shredded key, a payload gone or tampered
   * with. A key or store that cannot be reached now raises, so the caller is retried.
   */
  private async open(
    event: JournalEvent,
  ): Promise<Record<string, unknown> | null> {
    const { cipher, payloads } = this.deps;
    try {
      let plain: Buffer;
      if (event.payloadRef !== undefined) {
        const stored = await payloads.get(event.orgId, event.payloadRef.ref);
        if (stored === null) return null;
        plain = await cipher.openBlob(
          event.orgId,
          'journal.payload',
          journalPayloadSealContext(event, event.type),
          stored,
        );
      } else if (event.sealed !== undefined) {
        plain = await cipher.open(
          event.orgId,
          'journal.data',
          journalSealContext(event, event.type),
          event.sealed,
        );
      } else return null;
      const data: unknown = JSON.parse(plain.toString('utf8'));
      return data !== null && typeof data === 'object' && !Array.isArray(data)
        ? (data as Record<string, unknown>)
        : null;
    } catch (error) {
      if (
        error instanceof SealedContentError &&
        (error.reason === 'shredded' || error.reason === 'corrupt')
      )
        return null;
      if (error instanceof SyntaxError) return null;
      throw error;
    }
  }
}
