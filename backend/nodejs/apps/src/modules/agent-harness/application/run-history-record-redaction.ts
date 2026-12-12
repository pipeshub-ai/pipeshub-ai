import { ConflictError } from '../../../libs/errors/http.errors';
import { APPROVAL_EXPIRY_PRINCIPAL } from '../domain/execution';
import { parseContentRef } from '../domain/run-content';
import { historyWithoutRows, parseRunHistoryRef } from '../domain/run-history';
import type { HistoryTurnEntry } from '../domain/session-audience';
import type { JournalRecordIndex } from '../ports/journal-record-index';
import type { MemoryStore } from '../ports/memory-store';
import type {
  RunHistoryRedactionStore,
  StoredHistoryFields,
  StoredRunHistory,
} from '../ports/run-history-redaction';
import type { ExecutionService } from './execution-service';
import type { InteractionService } from './interaction-service';
import type { RunHistoryContent } from './run-history-content';
import type { RunInputSeal, StoredQueryInput } from './run-input-seal';

export interface RunHistoryRecordRedactionDependencies<Tx> {
  store: RunHistoryRedactionStore<Tx>;
  history: Pick<RunHistoryContent, 'read' | 'store'>;
  input: Pick<RunInputSeal, 'openInput' | 'sealInput'>;
  /** The runs that read a record (`find`), and the payloads a rewritten history no longer names (`dropPayloads`). */
  index: Pick<JournalRecordIndex<Tx>, 'find' | 'dropPayloads'>;
  memories: Pick<MemoryStore, 'delete'>;
  transaction: <T>(work: (tx: Tx) => Promise<T>) => Promise<T>;
}

/**
 * A deleted record's text leaves the harness's copies of conversation text beside the journal: the history each run
 * of a conversation that cited or read it was admitted with (replayed by a retry or a resume), and the memories its
 * turns proposed (recalled into later runs).
 *
 * - A history keeps no citations, so each entry of a row that names a record (`namingRows`) loses all its words,
 *   references and tool results (`historyWithoutRows`). Inline, plain or sealed, it is rewritten in the run document;
 *   by reference, it is sealed again and the parts it no longer names are deleted, in one transaction.
 * - A memory goes whole when its label names a record, a run that read one proposed it, or it comes from such a
 *   conversation with a label that cannot say what it was derived from.
 *
 * Fails closed: a store that cannot answer, or a run whose history changed while it was rewritten, raises, so the
 * caller's redaction is retried. Idempotent.
 */
export class RunHistoryRecordRedaction<Tx> {
  constructor(
    private readonly deps: RunHistoryRecordRedactionDependencies<Tx>,
  ) {}

  /**
   * How many run histories it rewrote and memories it deleted, and the runs that read a record or were given its
   * text (`runIds`, for `RecordApprovalExpiry`).
   */
  async redact(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<{ runs: number; memories: number; runIds: string[] }> {
    const ids = [
      ...new Set(recordIds.filter((id) => typeof id === 'string' && id !== '')),
    ];
    if (ids.length === 0) return { runs: 0, memories: 0, runIds: [] };
    const { store, index, memories } = this.deps;
    const { rowIds, sessionIds } = await store.namingRows(orgId, ids);
    const rows = new Set(rowIds);
    let runs = 0;
    const given = new Set<string>();
    if (rows.size > 0) {
      for (const run of await store.runsWithHistory(orgId, sessionIds)) {
        if (await this.redactRun(orgId, run, rows)) runs += 1;
        given.add(run.runId);
      }
    }
    const readers = [
      ...new Set((await index.find(orgId, ids)).map((r) => r.runId)),
    ];
    let deleted = 0;
    for (const memoryId of await store.memoriesNaming(
      orgId,
      ids,
      readers.filter((runId) => runId !== ''),
      sessionIds,
    )) {
      if (await memories.delete(orgId, memoryId)) deleted += 1;
    }
    return {
      runs,
      memories: deleted,
      runIds: [...new Set([...given, ...readers])].filter((id) => id !== ''),
    };
  }

  /** Whether it rewrote the run's history. */
  private async redactRun(
    orgId: string,
    run: StoredRunHistory,
    rows: ReadonlySet<string>,
  ): Promise<boolean> {
    const before = run.history;
    const owner = { orgId, sessionId: run.sessionId, runId: run.runId };
    const ref = parseRunHistoryRef(before.historyRef);
    let turns: HistoryTurnEntry[];
    if (ref !== null) {
      turns = await this.deps.history.read(owner, ref);
    } else {
      const opened = await this.deps.input.openInput(
        orgId,
        { runId: run.runId },
        before as StoredQueryInput,
      );
      const inline = (opened as { previousConversations?: unknown })
        .previousConversations;
      if (!Array.isArray(inline)) return false;
      turns = inline as HistoryTurnEntry[];
    }
    const next = historyWithoutRows(turns, rows);
    if (next === null) return false;
    await this.deps.transaction(async (tx) => {
      let after: StoredHistoryFields;
      if (ref !== null) {
        const stored = await this.deps.history.store(owner, next, tx);
        after =
          stored !== null
            ? { historyRef: stored }
            : { previousConversations: next };
      } else {
        const plain: Partial<StoredQueryInput> = {
          previousConversations: next,
        };
        after = await this.deps.input.sealInput(
          orgId,
          { runId: run.runId },
          plain as StoredQueryInput,
        );
      }
      // A failed compare rolls the transaction back, so the parts this attempt sealed go with it.
      if (
        !(await this.deps.store.replaceHistory(
          tx,
          orgId,
          run.runId,
          before,
          after,
        ))
      ) {
        throw new ConflictError(
          "A run's history changed while a deleted record was being removed from it. Try again.",
        );
      }
      if (ref !== null) {
        await this.deps.index.dropPayloads(
          tx,
          orgId,
          ref.parts.flatMap((part) => parseContentRef(part)?.storeRef ?? []),
        );
      }
    });
    return true;
  }
}

/**
 * A pending approval of a run that read a deleted record, or was given its text, can no longer be decided: its call's
 * arguments may quote the record. Each open interaction of such a run is expired through the same decision path the
 * approval deadline uses (`decision: 'expired'`), so the run goes on without the call and nobody can approve it.
 * Raises when a run cannot be read or resolved, so the caller's redaction is retried.
 */
export class RecordApprovalExpiry {
  constructor(
    private readonly deps: {
      executions: Pick<ExecutionService, 'get'>;
      interactions: Pick<InteractionService, 'resolveAll'>;
    },
  ) {}

  /** How many runs it expired interactions of. */
  async expire(orgId: string, runIds: readonly string[]): Promise<number> {
    let expired = 0;
    for (const runId of new Set(runIds)) {
      const run = await this.deps.executions.get(orgId, runId);
      const open = run?.openInteractions ?? [];
      if (run === null || open.length === 0) continue;
      await this.deps.interactions.resolveAll({
        orgId,
        runId,
        interactionIds: open,
        decision: 'expired',
        channel: 'system',
        by: APPROVAL_EXPIRY_PRINCIPAL,
        commandId: `record-redacted:${runId}:${String(run.revision)}`,
      });
      expired += 1;
    }
    return expired;
  }
}
