/** The fields of a stored run input that keep the history admission gave it (`run-input-seal.ts`, `run-history.ts`). */
export interface StoredHistoryFields {
  /** Kept in the document, in plaintext (a run stored before sealing, or with no data key). */
  previousConversations?: unknown;
  /** Kept in the document, sealed. */
  historySealed?: unknown;
  /** Kept beside the journal's payloads, sealed (`RunHistoryRef`). */
  historyRef?: unknown;
}

export const HISTORY_FIELDS = [
  'previousConversations',
  'historySealed',
  'historyRef',
] as const satisfies ReadonlyArray<keyof StoredHistoryFields>;

/** A run whose stored input keeps a history. */
export interface StoredRunHistory {
  runId: string;
  sessionId: string;
  history: StoredHistoryFields;
}

/**
 * What a deleted record's redaction reads and rewrites of the harness's copies of conversation text outside the
 * journal: the histories runs were admitted with, and the memories turns proposed. Every method is scoped by org.
 */
export interface RunHistoryRedactionStore<Tx> {
  /**
   * The conversation rows that cite or read one of the records, or carry no `sourcesRead` beside a row that cites one
   * (the rows a redaction clears), and their sessions.
   */
  namingRows(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<{ rowIds: string[]; sessionIds: string[] }>;
  /** The runs of the sessions whose stored input keeps a history. */
  runsWithHistory(
    orgId: string,
    sessionIds: readonly string[],
  ): Promise<StoredRunHistory[]>;
  /**
   * Writes `after` in place of the run's history fields while they still hold `before` (a field absent from either
   * is absent from the input); false when they changed or the run is gone.
   */
  replaceHistory(
    tx: Tx,
    orgId: string,
    runId: string,
    before: StoredHistoryFields,
    after: StoredHistoryFields,
  ): Promise<boolean>;
  /**
   * The memories whose label names one of the records, that one of `runIds` proposed, or that come from one of
   * `sessionIds` with no complete label (what they were derived from is unknown).
   */
  memoriesNaming(
    orgId: string,
    recordIds: readonly string[],
    runIds: readonly string[],
    sessionIds: readonly string[],
  ): Promise<string[]>;
}
