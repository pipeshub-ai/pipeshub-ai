import type { LabelledTurn } from '../domain/turn-labels';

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
 * they may reach another person's model, where their label allows it too. A run whose answer is not found is not among
 * them. `admittedAt` says which answers a run was given: one removed since then may still be in its own. Throws when the
 * chat can't be read.
 */
export type CountedAnswers = (scope: {
  orgId: string;
  sessionId: string;
  runs: ReadonlyArray<Pick<LabelledTurn, 'id' | 'admittedAt'>>;
}) => Promise<ReadonlySet<string>>;
