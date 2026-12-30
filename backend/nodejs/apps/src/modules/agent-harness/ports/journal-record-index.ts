import type { SealedContent } from '../domain/data-protection';
import type { PayloadRef } from '../domain/journal';

/** A run of a journal stream whose events hold text of a record. */
export interface JournalRecordRef {
  recordId: string;
  sessionId: string;
  streamId: string;
  /** '' for a session's own events, which belong to no run. */
  runId: string;
  /** The last event of the stream that named the record. */
  seq: number;
}

/** What an event's content was when it was read: the rewrite is refused if it changed since. */
export interface StoredEventContent {
  /** The inline sealed data's ciphertext. */
  ct?: string;
  /** The claim-checked payload's hash. */
  payloadHash?: string;
}

/**
 * The journal's record index (a deleted record's text leaves the journal): which streams and runs hold text of which
 * records, written in each append's transaction, and the content rewrite that removes it. An event's data is sealed,
 * so this is how a record's events are found without opening the org's journal.
 */
export interface JournalRecordIndex<Tx = unknown> {
  /** Records each ref; one recorded already keeps the higher `seq`. */
  record(
    orgId: string,
    refs: readonly JournalRecordRef[],
    tx?: Tx,
  ): Promise<void>;
  /** The refs of these records. */
  find(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<JournalRecordRef[]>;
  /**
   * Drops these refs (record and run) of one stream, whose events up to `throughSeq` no longer hold their text; a ref
   * an event after it named stays.
   */
  forget(
    orgId: string,
    streamId: string,
    refs: readonly Pick<JournalRecordRef, 'recordId' | 'runId'>[],
    throughSeq: number,
  ): Promise<void>;
  /** Record ids the index names, in order after `after`, from at most `limit` refs; `next` is null at the end. */
  recordIdsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<{ recordIds: string[]; next: string | null }>;
  /** Streams with events appended before the index existed, which were never indexed: at most `limit`. */
  unindexedStreams(orgId: string, limit: number): Promise<string[]>;
  /** The stream's events are all indexed. */
  markIndexed(orgId: string, streamId: string): Promise<void>;
  /**
   * Replaces an event's sealed content (inline `sealed`, or a claim-check `payloadRef`) where it is still `was`; false
   * when it changed since (or is now a tombstone).
   */
  rewrite(
    tx: Tx,
    orgId: string,
    event: { streamId: string; seq: number },
    was: StoredEventContent,
    next: { sealed: SealedContent } | { payloadRef: PayloadRef },
  ): Promise<boolean>;
  /**
   * Stamps every event of the run with a new `rev`, taken from the stream's counter: above any the stream gave before
   * and any the run's events carry, and never lowering one. A reader that meets a `rev` above the highest it holds, on
   * any page of a read, reads the run again; two rewrites never stamp the same value.
   */
  markRewritten(
    orgId: string,
    streamId: string,
    runId: string,
    /** The transaction of a content rewrite the stamp commits with; absent: its own. */
    tx?: Tx,
  ): Promise<void>;
  /** Deletes stored payloads by their payload store refs (a ref of another org or store is ignored). */
  dropPayloads(tx: Tx, orgId: string, refs: readonly string[]): Promise<void>;
}
