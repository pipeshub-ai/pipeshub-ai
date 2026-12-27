import type { RunCommand } from '../domain/commands';
import { HarnessRun } from '../domain/execution';
import type { StoredAnswer } from '../domain/started-actions';
import type { AddedMessage } from '../domain/steering';
import type { SourcesRead } from '../domain/sources-read';
import type { TurnLabel } from '../domain/turn-labels';
import type { AccountedConversation } from '../domain/session-import';

export interface ConversationRef {
  orgId: string;
  sessionId: string;
}

/** Who put a file on a question that does not say it itself. */
export interface FilePutBy {
  recordId: string;
  userId: string;
}

export interface UserTurn {
  query: string;
  appliedFilters?: Record<string, unknown>;
  chatMode: string;
  attachments: Array<Record<string, unknown>>;
  /** Whose files a question asked again carries: they stay theirs, whoever asks it now. */
  filesPutBy?: FilePutBy[];
  /** A collaborator sent it (SS2): recorded so history knows whose turn it is. */
  senderId?: string;
  /** The /command `query` was expanded from (SLASH1); a regenerate asks the same text again. */
  command?: RunCommand;
  /** A card reply's option ids, already checked against the cards its conversation showed. */
  answers?: Array<{ questionUuid: string; optionIds: string[]; text?: string }>;
  /** Text typed after a card: whether it answers the card, decided at admission (`historyOpenCardReply`). */
  openCardReply?: boolean;
  /** Fields the host of a pinned turn stores on its question (`TurnRowFields.question`); never the harness's own. */
  hostFields?: Record<string, unknown>;
}

/** A question taken back to be asked again, and whose it was. */
export interface RetractedQuestion extends UserTurn {
  questionId: string;
  /** Who asked it; absent when the row names no one: the chat owner's. */
  askedBy?: string;
}

/** The turn a regenerate took back: its question, and the messages added while it was answered, in their order. */
export interface RetractedTurn extends RetractedQuestion {
  added: AddedMessage[];
}

export type ConversationStatus = 'Complete' | 'Failed';

/**
 * What a durable run leaves in its conversation, projected from its journal
 * (P1.8): the answer in the legacy `completion_data` shape, preceded by the
 * questions it asked (the legacy `tools[]` rows), or a failure message.
 */
export type RunTranscript = (
  | {
      kind: 'answer';
      completion: Record<string, unknown>;
      questions: Array<{ toolData: unknown }>;
    }
  | {
      kind: 'failure';
      code: string;
      message: string;
      /** `mcp_tool_withdrawn`: the servers' labels, which the web app's words name (WP-84); absent: none. */
      servers?: string[];
      /** `operator_stopped`: the operator control's scope and reason, which the web app words (ADR-OPS-01 D5). */
      stop?: { scope: string; reason: string };
      /** `out_of_memory`: the sandbox's memory limit in MB, which the web app names (R31GVISO-FU-3). */
      memoryLimitMb?: number;
      /**
       * The run's steering messages, kept with the failure (C-21), and the answers it gave before them; absent: none.
       */
      parts?: Array<Record<string, unknown>>;
      /** What the run's tools read before it failed; absent: not known. */
      sourcesRead?: SourcesRead;
    }
) & {
  /**
   * The turn's confidentiality label (P2.5a), stored with the run and on its
   * answer. Absent: an unlabelled turn.
   */
  label?: TurnLabel;
};

/** Transcript projection owned by the conversation module; writes join `tx`. */
export interface ConversationWriter<Tx = unknown> {
  /**
   * Appends the user turn and returns its message key. `accounted`: the
   * session's counter and ledger as this transaction already holds them (its
   * creation, or its bind with the ledger the import planned); the session is
   * then not read again, and that ledger is saved with the turn.
   */
  appendUserTurn(
    ref: ConversationRef,
    turn: UserTurn,
    tx: Tx,
    accounted?: AccountedConversation,
  ): Promise<string>;

  /**
   * The answer `answerId` of this conversation in this org, null when it is
   * none: the run that wrote it, its steps and who asked for it. Asked before anything about
   * the conversation's runs, so an id from elsewhere is not found rather than told the conversation's state (QA-26).
   * The error row a failed run left in its place is an answer too.
   */
  findAnswer(
    ref: ConversationRef,
    answerId: string,
    tx: Tx,
  ): Promise<StoredAnswer | null>;

  /**
   * Regenerate (UX3): when `answerId` is the conversation's last answer,
   * removes that turn (its question, the answer and any rows between) and
   * returns the question as stored, to be asked again, with the messages
   * added to it (`added`), which wait on the new run. Null otherwise; nothing
   * is removed. Not an accounted harness write, so the next import realigns
   * the journal's history to the conversation (MG-2c).
   * That answer may be the error row a failed run left in its place.
   */
  retractLastAnswer(
    ref: ConversationRef,
    answerId: string,
    tx: Tx,
  ): Promise<RetractedTurn | null>;

  /**
   * Persists the final answer for a completed run. False when the run's
   * durable session no longer exists for its actor (the owner, or for a
   * collaborator's run the session it was admitted into, SS2).
   */
  saveCompletedConversation(
    run: HarnessRun,
    completion: Record<string, unknown>,
    tx: Tx,
  ): Promise<boolean>;

  /**
   * Harness major 2: writes the run's transcript in the commit transaction.
   * False when the run's durable session no longer exists for its actor.
   */
  saveRunTranscript(
    run: HarnessRun,
    transcript: RunTranscript,
    tx: Tx,
  ): Promise<boolean>;

  /** Whether the run's durable session still exists, the one `saveRunTranscript` writes (QA21-F4). */
  runSessionExists(run: HarnessRun): Promise<boolean>;

  setConversationStatus(
    run: Pick<HarnessRun, 'orgId' | 'sessionId' | 'actorId' | 'sessionRole'>,
    status: ConversationStatus,
    now: number,
    tx: Tx,
  ): Promise<void>;
}
