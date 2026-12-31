import { pinsHistory } from '../domain/admission';
import type { HarnessRun, RunInputSnapshot } from '../domain/execution';
import { joinLabels, type TurnLabel } from '../domain/turn-labels';

/** What a host's maker is given for one row a pinned turn's run writes. */
export interface HostAnswerInput {
  run: HarnessRun;
  /** The turn's label; absent on a failure, or when nothing recorded one. */
  label: TurnLabel | undefined;
  /** The row as the harness built it. */
  row: Readonly<Record<string, unknown>>;
}

/** Fields a host adds to the answer of a turn whose earlier turns it pinned, made from the run, its label and the host's basis. */
export type HostAnswerFieldsMaker = (
  input: HostAnswerInput,
) => Record<string, unknown>;

let maker: HostAnswerFieldsMaker | undefined;

/** Sets the build's maker once, at startup; undefined clears it. */
export function setHostAnswerFields(
  next: HostAnswerFieldsMaker | undefined,
): HostAnswerFieldsMaker | undefined {
  const previous = maker;
  maker = next;
  return previous;
}

/** What a build's maker keeps of an admitted input for the answer's fields (`RunInputSnapshot.hostBasis`). */
export type HostInputBasisMaker = (
  input: Readonly<RunInputSnapshot>,
) => Record<string, unknown>;

let basisMaker: HostInputBasisMaker | undefined;

/** Sets the build's maker once, at startup; undefined clears it. */
export function setHostInputBasis(
  next: HostInputBasisMaker | undefined,
): HostInputBasisMaker | undefined {
  const previous = basisMaker;
  basisMaker = next;
  return previous;
}

/** The input without what a build's maker keeps of one, or what was sent as that. */
export function withoutHostBasis({
  hostBasis: _kept,
  ...rest
}: RunInputSnapshot): RunInputSnapshot {
  return rest;
}

/**
 * The input as it is admitted, with what the build's maker keeps of it. Without a maker, or when it throws, it has
 * none, whatever was sent: a maker of answer fields that finds none knows nothing of the input.
 */
export function withHostBasis(input: RunInputSnapshot): RunInputSnapshot {
  const rest = withoutHostBasis(input);
  if (basisMaker === undefined) return rest;
  try {
    return { ...rest, hostBasis: basisMaker(rest) };
  } catch {
    return rest;
  }
}

/** What the build's maker adds to `row`; nothing when there is none or it throws. */
const madeFields = (
  run: HarnessRun,
  row: Readonly<Record<string, unknown>>,
  label: TurnLabel | undefined,
): Record<string, unknown> => {
  if (maker === undefined) return {};
  try {
    return maker({ run, label, row });
  } catch {
    return {};
  }
};

/**
 * The fields stored on a row a run writes for its turn (its answer, the failure in its place, a question card). When
 * the run's host pinned its earlier turns (`HarnessRun.turnRows`): the host's own, the question it answers, and what
 * the build's maker adds to an answer or a failure. A run on its own (a 1:1 chat) gets the maker's fields on its
 * answer or failure only. A maker that throws adds nothing, so the row is stored as the harness built it, never
 * without its run's other fields.
 */
export function hostRowFields(
  run: HarnessRun,
  row: Readonly<Record<string, unknown>>,
  label?: TurnLabel,
): Record<string, unknown> {
  const answer =
    row['messageType'] === 'bot_response' || row['messageType'] === 'error';
  if (run.turnRows === undefined) {
    if (!answer) return {};
    // A pinned run whose host gave no row fields still saw the pinned turns: its answer is stored unknown all the
    // same, or a tool-free answer would keep a complete, empty label that a private copy passes.
    if (pinsHistory(run)) return { label: joinLabels([label ?? null, null]) };
    // A run on its own: its label already joins the earlier runs it saw, so the maker labels its answer from it as
    // it labels a group turn's, and a 1:1 chat that later becomes a group chat shows it by the same rule (NB-12).
    // The row's harness label is the run's own; a maker never replaces it.
    const { label: _made, ...made } = madeFields(run, row, label);
    return made;
  }
  const made = answer ? madeFields(run, row, label) : {};
  return {
    ...(run.turnRows.answer ?? {}),
    inReplyTo: run.userMessageKey,
    runId: run.runId,
    ...made,
    // The run's label counts its own work only: the earlier turns its host pinned are labelled by the host (the maker,
    // above). A reader of the harness label alone (a private copy, memory, a later run's history) would take the
    // answer for one built on nothing, so the row stores it unknown: such a reader stubs it, as it does a row the
    // harness never labelled.
    ...(answer ? { label: joinLabels([label ?? null, null]) } : {}),
  };
}
