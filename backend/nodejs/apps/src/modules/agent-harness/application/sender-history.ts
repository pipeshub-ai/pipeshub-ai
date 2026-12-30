import type { JournalEvent } from '../domain/journal';
import type { SourcesGiven } from '../domain/sources-given';
import { redactEventData } from '../domain/journal-record-redaction';

/** The turn whose sender's earlier turns are checked. */
export interface SenderHistoryQuery {
  orgId: string;
  actorId: string;
  /** Absent: a new chat, asked only for what its question picks (`picks`). */
  sessionId?: string;
  /** The sources the question picks, as its input names them; absent when it picks none. */
  picks?: {
    appliedFilters?: Record<string, unknown>;
    filters?: unknown;
    /** Records searched beside the filters. */
    recordIds?: string[];
  };
  /** The agent whose chat this is; absent: the person's own chat. */
  agentKey?: string;
  /** Regenerate: this answer and its question leave the chat, so neither is a turn before this one. */
  leaving?: string;
}

/** What a turn's model is given of its chat's earlier turns. */
export interface SenderHistory {
  /**
   * Set when its sender can't open a source of one of their earlier answers now: the earlier turns in place of the
   * session's own (`AdmitRunCommand.pinnedHistory`), each answer the chat hides from them left empty.
   */
  withheld?: {
    turns: Array<Record<string, unknown>>;
    /** Names what was left out: the same while the same sources are lost, another once that changes. */
    key: string;
  };
  /** What the answers it is given used, and what it picks that its sender can't open (`SourcesGiven`): its own answer is then judged by it too. */
  given: SourcesGiven;
  /**
   * The runs of others whose answers the reader check shows the sender whole: no other answer of theirs is given. The
   * label check is not told here, so an answer the chat shows by its label alone is not among them.
   */
  shownRuns?: string[];
  /** The check could not answer for a source (the access service or the time was out): what it leaves out is unknown. */
  unchecked?: true;
  /** The `seq` of the last message the check read, 0 for none: `given` says nothing of one written after it. */
  through?: number;
}

/**
 * The conversation module's check of what a turn's model may be given of the chat's earlier turns; `null` when the chat
 * is not the org's. An answer whose sources could not be checked counts as one the chat hides, and one that can't say
 * what its run read as one that read a lost source. A history that can't be read rejects, and the turn is not admitted.
 */
export type SenderHistoryCheck = (
  query: SenderHistoryQuery,
) => Promise<SenderHistory | null>;

const ENGINE_STATE_EVENTS: ReadonlySet<string> = new Set([
  'engine.checkpointed',
  'engine.snapshotted',
]);

/**
 * The session's journal as a run with pinned earlier turns reads it: an engine's state from another run names no
 * stored object, so the run's engine starts fresh instead of resuming a conversation that holds the turns left out.
 * The run's own state stays, for its next attempt.
 */
export const withoutOthersEngineState = (
  events: JournalEvent[],
  runId: string,
): JournalEvent[] =>
  events.map((event) => {
    if (event.runId === runId || !ENGINE_STATE_EVENTS.has(event.type)) {
      return event;
    }
    const redacted = redactEventData(
      event.type,
      event.data ?? {},
      new Set(),
      true,
    );
    return redacted === null ? event : { ...event, data: redacted.data };
  });
