import { createHash } from 'node:crypto';
import { canonicalJsonBytes } from '../contracts/canonical-json';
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
      const ids = new Set(
        taken.flatMap((item) =>
          Array.isArray(item)
            ? item.filter((id): id is string => typeof id === 'string')
            : [],
        ),
      );
      await index.record(
        appended.orgId,
        [...ids].map((recordId) => ({
          recordId,
          sessionId: appended.sessionId,
          streamId: appended.streamId,
          runId: appended.runId ?? '',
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
}

/**
 * A deleted record's text leaves the journal (`domain/journal-record-redaction.ts`): the events its record index
 * names are opened, rewritten without it and sealed again under the same envelope; a claim-checked event gets a new
 * payload, and the payloads the rewrite no longer names are deleted in the same transaction. The index rows go last,
 * so a call that stopped part way is found again by a retry or the deleted-record sweep. Idempotent.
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
      { deleted: Set<string>; runs: Set<string> }
    >();
    for (const ref of await this.deps.index.find(orgId, ids)) {
      const stream = streams.get(ref.streamId) ?? {
        deleted: new Set(),
        runs: new Set(),
      };
      stream.deleted.add(ref.recordId);
      stream.runs.add(ref.runId);
      streams.set(ref.streamId, stream);
    }
    let events = 0;
    for (const [streamId, { deleted, runs }] of streams) {
      await this.eachEvent(orgId, streamId, async (event) => {
        const naming = RECORD_NAMING_EVENTS.has(event.type);
        const inScope = runs.has(event.runId ?? '');
        if (!naming && !(inScope && TOOL_RESULT_EVENTS.has(event.type))) return;
        if (await this.rewrite(event, deleted, inScope)) events += 1;
      });
      await this.deps.index.forget(orgId, streamId, [...deleted]);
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
          });
        }
      });
      await this.deps.index.record(orgId, refs);
      await this.deps.index.markIndexed(orgId, streamId);
    }
    return { recordIds: [...found].sort(), more: streams.length > limit };
  }

  private async eachEvent(
    orgId: string,
    streamId: string,
    visit: (event: JournalEvent) => Promise<void>,
  ): Promise<void> {
    let after = 0;
    for (;;) {
      const page = await this.deps.journal.readStream(
        orgId,
        streamId,
        after,
        STREAM_PAGE,
      );
      for (const event of page) if (event.erased !== true) await visit(event);
      const last = page[page.length - 1];
      if (last === undefined || page.length < STREAM_PAGE) return;
      after = last.seq;
    }
  }

  /** Whether it rewrote the event. */
  private async rewrite(
    read: JournalEvent,
    deleted: ReadonlySet<string>,
    inScope: boolean,
  ): Promise<boolean> {
    let event: JournalEvent | undefined = read;
    for (
      let attempt = 0;
      attempt < REWRITE_ATTEMPTS && event !== undefined;
      attempt++
    ) {
      const data = await this.open(event);
      const next =
        data === null
          ? null
          : redactEventData(event.type, data, deleted, inScope);
      if (next === null) return false;
      const current: JournalEvent = event;
      const written = await this.deps.transaction(async (tx) => {
        const content = await this.seal(
          current,
          canonicalJsonBytes(next.data),
          tx,
        );
        if (
          !(await this.deps.index.rewrite(
            tx,
            current.orgId,
            current,
            content.was,
            content.next,
          ))
        )
          return false;
        await this.deps.index.dropPayloads(tx, current.orgId, [
          ...next.droppedRefs,
          ...(current.payloadRef !== undefined ? [current.payloadRef.ref] : []),
        ]);
        return true;
      });
      if (written) return true;
      // Another redaction rewrote it, or the session was erased: read it again.
      const [again] = await this.deps.journal.readStream(
        current.orgId,
        current.streamId,
        current.seq - 1,
        1,
      );
      event =
        again?.seq === current.seq && again.erased !== true ? again : undefined;
    }
    return false;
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
