/**
 * Whether an org lets collaborators send turns into conversations shared with
 * them (SS2). Since CTL-5 it comes with the agent harness (the Labs switch is
 * retired); the platform adapter always answers yes.
 */
export interface CollaboratorTurnsSetting {
  enabled(orgId: string): Promise<boolean>;
}

/**
 * Of these runs of a chat, those whose stored answer's own steps and list allow it to a reader who did not ask: only
 * they may reach another person's model, where their label allows it too. A run whose answer is not found, or was
 * removed, is not among them, nor is any after it. Throws when the chat can't be read.
 */
export type CountedAnswers = (scope: {
  orgId: string;
  sessionId: string;
  /** Ended runs with a label, newest first: each stored its answer in the same write. */
  runIds: readonly string[];
  /** Aborted: nobody waits for the answer any more. */
  signal?: AbortSignal;
}) => Promise<ReadonlySet<string>>;
