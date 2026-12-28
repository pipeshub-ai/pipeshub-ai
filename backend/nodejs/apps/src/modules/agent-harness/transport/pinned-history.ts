import type { Request } from 'express';
import type { TurnRowFields } from '../domain/execution';

/** The earlier turns a build chose for a turn's model, as `previousConversations` entries. */
export interface PinnedTurnHistory {
  previousConversations: Array<Record<string, unknown>>;
  /** The question repeats words whose sources nobody names (`withUnnamedWords`). */
  unnamedWords?: true;
  /** What the build stores on the turn's rows beside the harness's own fields; absent: nothing. */
  rows?: PinnedTurnRows;
}

/** Fields a build stores on the rows of a turn whose earlier turns it pinned (`TurnRowFields`). */
export type PinnedTurnRows = TurnRowFields;

/** How a build pins a turn. */
export interface PinOptions {
  /**
   * Body fields the build's own checks served for this turn (they named, checked and stored what the field asks), so
   * the harness takes the turn with them; the run never carries them. Any other field the harness does not know still
   * keeps the turn on today's loop.
   */
  hostFields?: readonly string[];
}

interface Pin {
  build: () => Promise<PinnedTurnHistory>;
  hostFields: ReadonlySet<string>;
}

// Keyed by the request object a guard saw, so nothing a client sends can set or clear it.
const pins = new WeakMap<Request, Pin>();

/**
 * Pins the earlier turns this turn's model is given, should the agent harness serve it: a build's own turn checks,
 * mounted in front of the harness, hold the rules for which earlier turns the sender's model may be told. `build` runs
 * only once the turn is bound for the harness, just before admission; when it throws, today's loop serves the turn.
 */
export const pinTurnHistory = (
  req: Request,
  build: () => Promise<PinnedTurnHistory>,
  options: PinOptions = {},
): void => {
  pins.set(req, { build, hostFields: new Set(options.hostFields ?? []) });
};

/** What a guard in front of the harness pinned for this turn's earlier turns; undefined: nothing. */
export const pinnedTurnHistory = (
  req: Request,
): (() => Promise<PinnedTurnHistory>) | undefined => pins.get(req)?.build;

/** The body fields a guard served for a pinned turn; empty when nothing is pinned. */
export const pinnedHostFields = (req: Request): ReadonlySet<string> =>
  pins.get(req)?.hostFields ?? new Set<string>();
