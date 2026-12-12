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
  ANSWER_FINALIZED,
  CITATIONS_RECORDED,
  journalRecordIds,
  RECORD_NAMING_EVENTS,
  redactEventData,
  RUN_TEXT_EVENTS,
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
import type { RunHistoryRedactionStore } from '../ports/run-history-redaction';
import type { StoredObjectPurger } from '../ports/sandbox-snapshots';
import { historyWithoutRows } from '../domain/run-history';
import type { HistoryTurnEntry } from '../domain/session-audience';
import {
  INLINE_CONTENT_REF_PREFIX,
  inlineContentRef,
  parseContentRef,
} from '../domain/run-content';
import type { EnvelopeCipher } from './envelope-cipher';
import { payloadsWithin } from './payloads-within';
import { openRunContent, sealRunContent } from './run-content-service';

/** A run that journaled one of these appends nothing more (`TERMINAL_EVENTS` of the stream service). */
const RUN_ENDED: ReadonlySet<string> = new Set([
  'run.completed',
  'run.cancelled',
  'run.failed',
  'run.quarantined',
]);

const SESSION_IMPORTED = 'session.imported';
const CHILD_SPAWNED = 'child.spawned';
const HISTORY_LABELLED = 'x.pipeshub.history.labelled';

/** An event's next data, prepared inside the rewrite's transaction (where new content is stored); null: unchanged. */
type Rewriting<Tx> = (
  data: Record<string, unknown>,
) => Promise<
  | null
  | ((
      tx: Tx,
    ) => Promise<{ data: Record<string, unknown>; droppedRefs: string[] }>)
>;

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
  /**
   * The conversation rows that name the records, and their sessions: the history a session imported into a run
   * (`session.imported`) is found by them, as the record index does not name it. Absent: imports are left as they are.
   */
  importedHistory?: Pick<RunHistoryRedactionStore<Tx>, 'namingRows'>;
  /**
   * Deletes the stored objects (an engine's state, a sandbox snapshot) a rewritten event stops naming. Absent: a run
   * whose engine state must go fails the call, so the record stays to be redacted once it is there.
   */
  objects?: StoredObjectPurger;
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

  /**
   * How many events it rewrote. `keepRefs`: the index refs stay, and `forget` drops them once the caller's later steps
   * (run histories, memories, approvals) have used the runs they name; a failure before that leaves them for a retry.
   * `redacted`: which of some records an earlier redaction already removed, so an answer whose every source is now
   * deleted, across calls, loses all of its text.
   */
  async redact(
    orgId: string,
    recordIds: readonly string[],
    options: {
      keepRefs?: boolean;
      redacted?: (recordIds: readonly string[]) => Promise<readonly string[]>;
    } = {},
  ): Promise<{ events: number; forget?: () => Promise<void> }> {
    const ids = [
      ...new Set(recordIds.filter((id) => typeof id === 'string' && id !== '')),
    ];
    if (ids.length === 0) return { events: 0 };
    const naming =
      this.deps.importedHistory === undefined
        ? null
        : await this.deps.importedHistory.namingRows(orgId, ids);
    const found = await this.deps.index.find(orgId, ids);
    found.push(...(await this.rediscover(orgId, ids, found, naming)));
    const streams = new Map<
      string,
      { deleted: Set<string>; runs: Set<string>; refs: JournalRecordRef[] }
    >();
    for (const ref of found) {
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
    const forgets: Array<() => Promise<void>> = [];
    // The first failure, raised once every independent stream was tried: its refs stay, so a retry finds it again.
    let failure: { error: unknown } | null = null;
    try {
      for (const [streamId, { deleted, runs, refs }] of streams) {
        /**
         * Each run's first event this call or an earlier one that stopped may have rewritten: its readers are told
         * even when this call finds the rewrite done already.
         */
        const rewrittenFrom = new Set<string>();
        const ended = new Set<string>();
        // What each run read (its citation state), before its answer: whether the answer had a source left.
        const reads = new Map<string, Set<string>>();
        let through: number;
        try {
          through = await this.eachEvent(orgId, streamId, async (event) => {
            if (RUN_ENDED.has(event.type) && event.runId !== undefined)
              ended.add(event.runId);
            const namingEvent = RECORD_NAMING_EVENTS.has(event.type);
            const inScope = runs.has(event.runId ?? '');
            if (
              !namingEvent &&
              !(
                inScope &&
                (TOOL_RESULT_EVENTS.has(event.type) ||
                  RUN_TEXT_EVENTS.has(event.type))
              )
            )
              return;
            const runReads = reads.get(event.runId ?? '') ?? new Set<string>();
            reads.set(event.runId ?? '', runReads);
            if (event.type === CITATIONS_RECORDED) {
              const data = await this.open(event);
              for (const id of journalRecordIds(event.type, data ?? {}))
                runReads.add(id);
            }
            const rewritten = await this.rewrite(event, async (data) => {
              const gone = await this.goneFor(
                event.type,
                data,
                deleted,
                runReads,
                options.redacted,
              );
              const next = redactEventData(
                event.type,
                data,
                gone,
                inScope,
                runReads,
              );
              if (next === null) return null;
              // Before the rewrite: a delete that fails leaves the event naming the object, so a retry finds it.
              await this.purge(orgId, next.droppedObjects ?? []);
              return () => Promise.resolve(next);
            });
            if (rewritten) events += 1;
            if (
              event.runId !== undefined &&
              !rewrittenFrom.has(event.runId) &&
              (rewritten || inScope)
            )
              rewrittenFrom.add(event.runId);
          });
        } catch (error) {
          failure ??= { error };
          continue;
        } finally {
          // Before the refs go, and when the scan failed part way too: what committed is told to every reader.
          for (const runId of rewrittenFrom) {
            await this.deps.index.markRewritten(orgId, streamId, runId);
            rewrittenRuns.add(runId);
          }
        }
        // Only the refs found before the scan, of runs that have ended: a run still going may journal more of the
        // record's text (a tool result names no record), so its ref stays for the next call or the sweep.
        const ending = refs.filter(
          (ref) => ref.runId === '' || ended.has(ref.runId),
        );
        const scanned = through;
        forgets.push(() =>
          this.deps.index.forget(orgId, streamId, ending, scanned),
        );
      }
      try {
        events += await this.redactImports(orgId, naming, rewrittenRuns);
      } catch (error) {
        failure ??= { error };
      }
    } finally {
      // Rewrites that committed are told even when a stream failed.
      if (rewrittenRuns.size > 0)
        this.deps.rewritten?.(orgId, [...rewrittenRuns]);
    }
    if (failure !== null) throw failure.error;
    const forget = async (): Promise<void> => {
      for (const drop of forgets) await drop();
    };
    if (options.keepRefs === true) return { events, forget };
    await forget();
    return { events };
  }

  /**
   * The records an answer counts as deleted: this call's, and those of its citations and reads an earlier redaction
   * removed (`redacted`), so its last source going takes all of its text. Other events: this call's.
   */
  private async goneFor(
    type: string,
    data: Record<string, unknown>,
    deleted: ReadonlySet<string>,
    reads: ReadonlySet<string>,
    redacted:
      ((ids: readonly string[]) => Promise<readonly string[]>) | undefined,
  ): Promise<ReadonlySet<string>> {
    if (type !== ANSWER_FINALIZED || redacted === undefined) return deleted;
    const others = [
      ...new Set([...reads, ...journalRecordIds(type, data)]),
    ].filter((id) => !deleted.has(id));
    if (others.length === 0) return deleted;
    return new Set([...deleted, ...(await redacted(others))]);
  }

  /**
   * Refs of the records an older redactor dropped, or never wrote: the streams of the sessions whose rows name the
   * records (and the child runs they spawned) that the index names none of, read again and recorded.
   */
  private async rediscover(
    orgId: string,
    recordIds: readonly string[],
    known: readonly JournalRecordRef[],
    naming: { sessionIds: string[] } | null,
  ): Promise<JournalRecordRef[]> {
    if (naming === null) return [];
    const indexed = new Set(known.map((ref) => ref.sessionId));
    const wanted = new Set(recordIds);
    const refs: JournalRecordRef[] = [];
    for (const sessionId of naming.sessionIds) {
      if (indexed.has(sessionId)) continue;
      const pending = [sessionId];
      for (const streamId of pending) {
        await this.eachEvent(orgId, streamId, async (event) => {
          if (event.type === CHILD_SPAWNED) {
            const child = (await this.open(event))?.childRunId;
            if (typeof child === 'string' && !pending.includes(child))
              pending.push(child);
            return;
          }
          if (!RECORD_NAMING_EVENTS.has(event.type)) return;
          for (const recordId of journalRecordIds(
            event.type,
            (await this.open(event)) ?? {},
          ))
            if (wanted.has(recordId))
              refs.push({
                recordId,
                sessionId: event.sessionId,
                streamId,
                runId: event.runId ?? '',
                seq: event.seq,
              });
        });
      }
    }
    if (refs.length > 0) await this.deps.index.record(orgId, refs);
    return refs;
  }

  /**
   * The histories the sessions of the rows that name the records imported into their runs (`session.imported`), without
   * what those rows gave the model (`historyWithoutRows`), sealed again under a new digest; the import's label
   * (`x.pipeshub.history.labelled`) follows the digest, so the worker still counts the import by it. How many events
   * it rewrote.
   */
  private async redactImports(
    orgId: string,
    naming: { rowIds: string[]; sessionIds: string[] } | null,
    rewrittenRuns: Set<string>,
  ): Promise<number> {
    if (naming === null || naming.rowIds.length === 0) return 0;
    const rows = new Set(naming.rowIds);
    let events = 0;
    for (const sessionId of naming.sessionIds) {
      // Each run's import digest as it stands after this pass: its label is aligned to it.
      const digests = new Map<string, string>();
      await this.eachEvent(orgId, sessionId, async (event) => {
        const runId = event.runId ?? '';
        let rewritten = false;
        if (event.type === SESSION_IMPORTED) {
          rewritten = await this.rewrite(event, (data) =>
            this.importWithout(event, data, rows),
          );
          const now = await this.reread(event);
          const digest =
            now === undefined ? null : (await this.open(now))?.transcriptDigest;
          if (typeof digest === 'string') digests.set(runId, digest);
        } else if (event.type === HISTORY_LABELLED && digests.has(runId)) {
          const digest = digests.get(runId) as string;
          rewritten = await this.rewrite(event, (data) =>
            Promise.resolve(
              data.transcriptDigest === digest
                ? null
                : async (tx: Tx) => {
                    await this.stamp(event, tx);
                    return {
                      data: { ...data, transcriptDigest: digest },
                      droppedRefs: [],
                    };
                  },
            ),
          );
        }
        if (rewritten) {
          events += 1;
          rewrittenRuns.add(runId);
        }
      });
    }
    return events;
  }

  /** A `session.imported` event's data without what `rows` gave the model; null when its history names none of them. */
  private async importWithout(
    event: JournalEvent,
    data: Record<string, unknown>,
    rows: ReadonlySet<string>,
  ): ReturnType<Rewriting<Tx>> {
    const ref = data.transcriptRef as
      { ref?: unknown; hash?: unknown; size?: unknown } | undefined;
    if (typeof ref?.ref !== 'string') return null;
    const raw = ref.ref;
    const sealed = parseContentRef(raw);
    let bytes: Buffer | null = null;
    if (raw.startsWith(INLINE_CONTENT_REF_PREFIX))
      bytes = Buffer.from(
        raw.slice(INLINE_CONTENT_REF_PREFIX.length),
        'base64url',
      );
    else if (sealed !== null)
      bytes = await openRunContent(
        this.deps.cipher,
        this.deps.payloads,
        {
          orgId: event.orgId,
          sessionId: event.sessionId,
          runId: sealed.writerRunId,
        },
        sealed.storeRef,
      );
    if (bytes === null) return null;
    const turns: unknown = JSON.parse(bytes.toString('utf8'));
    if (!Array.isArray(turns)) return null;
    const kept = historyWithoutRows(turns as HistoryTurnEntry[], rows);
    if (kept === null) return null;
    const plain = canonicalJsonBytes(kept);
    const hash = sha256(plain);
    return async (tx) => {
      // The run's readers are told in the rewrite's own transaction: a stamp that fails takes the rewrite with it, so
      // a retry finds the import unredacted and does both again.
      await this.stamp(event, tx);
      if (sealed === null) {
        const inline = inlineContentRef(plain);
        return {
          data: {
            ...data,
            transcriptRef: inline,
            transcriptDigest: inline.hash,
          },
          droppedRefs: [],
        };
      }
      // Stored in the rewrite's transaction: a rollback takes it, and the old seal goes in the same one.
      const stored = await sealRunContent(
        this.deps.cipher,
        payloadsWithin(this.deps.payloads, tx),
        {
          orgId: event.orgId,
          sessionId: event.sessionId,
          runId: sealed.writerRunId,
        },
        plain,
      );
      return {
        data: {
          ...data,
          transcriptRef: { ref: stored.ref, hash, size: plain.length },
          transcriptDigest: hash,
        },
        droppedRefs: [sealed.storeRef],
      };
    };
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
    rewriting: Rewriting<Tx>,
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
      const prepare = await rewriting(data);
      if (prepare === null) return false;
      const current: JournalEvent = event;
      const written = await this.deps
        .transaction(async (tx) => {
          const next = await prepare(tx);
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

  /** Stamps the event's run as rewritten (`markRewritten`), in the rewrite's transaction. */
  private stamp(event: JournalEvent, tx: Tx): Promise<void> {
    return this.deps.index.markRewritten(
      event.orgId,
      event.streamId,
      event.runId ?? '',
      tx,
    );
  }

  /** Deletes stored objects for good; one already gone counts as deleted. Raises when one is not deleted. */
  private async purge(
    orgId: string,
    objectIds: readonly string[],
  ): Promise<void> {
    if (objectIds.length === 0) return;
    const { objects } = this.deps;
    if (objects === undefined)
      throw new Error(
        'No object store to delete the stored engine state of a deleted record',
      );
    for (const objectId of objectIds) await objects.purge(orgId, objectId);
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
