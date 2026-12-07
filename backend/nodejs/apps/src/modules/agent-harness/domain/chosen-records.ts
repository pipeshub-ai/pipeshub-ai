/**
 * The records a person chose for a conversation, carried in a run's spec (`x.pipeshub.chosenRecordIds`).
 *
 * The set is derived once, on the server, from the conversation's own record, never from a request: a build
 * supplies it through `HarnessEdition.chosenRecordIds`, and this build supplies none, so no spec carries the field.
 * It reaches a run's spec when a live worker reads it (worker feature `chosen_records`), and every durable child
 * run of that run carries it unchanged, as `inheritedGrants` is carried.
 *
 * A source that fails, or answers something the contract refuses, is never silent: the spec carries no set and says so
 * (`x.pipeshub.chosenRecordsUnavailable`, on the same terms as the field), so the run filters nothing by the set and
 * its answer carries a notice. A source that answers none, and a build with no source, pin nothing and say nothing.
 */

/** Where the set is read for: the verified admission's own org, actor and conversation (never a request's fields). */
export interface ChosenRecordsScope {
  orgId: string;
  actorId: string;
  /** Absent for a turn that starts its conversation, which has no record yet. */
  sessionId?: string;
}

/**
 * The run notice (`x.pipeshub.run.notice`) that tells the person an earlier choice could not be loaded for this
 * answer. Node journals it itself when the conversation has chosen records (or the source failed) and no live worker
 * reads them (`chosen_records`): nothing in a spec can carry the choice to a worker that does not read it, so the
 * run says so and is never silent. Only the admission and a child's spawn write it, from the configured source.
 */
export const CHOSEN_RECORDS_UNAVAILABLE_NOTICE =
  'chosen_records_unavailable' as const;

/** What the configured source supplies: the record ids chosen for the conversation; empty or null: none. */
export type ChosenRecordIdsSource = (
  scope: ChosenRecordsScope,
) => Promise<readonly string[] | null | undefined>;

/** What admission read for a run that requires `chosen_records`: the set, or the marker that it could not be derived. */
export type ChosenRecordsPin = Exclude<ChosenRecordsOutcome, { kind: 'none' }>;

/** The contract's bound (`SelectionIds` allows 200 ids a request selects below app level). */
export const MAX_CHOSEN_RECORDS = 200;

const RECORD_ID = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;

/**
 * What the configured source's answer comes to: no set (a source that answers null, undefined or an empty list, which
 * is a real answer), a set a spec can pin, or an answer that cannot be used (see `classifyChosenRecordIds`).
 */
export type ChosenRecordsOutcome =
  | { readonly kind: 'none' }
  | { readonly kind: 'ids'; readonly ids: string[] }
  | { readonly kind: 'unavailable' };

/**
 * The set as the spec pins it: sorted and unique, so the pin's digest is stable. Anything the contract would refuse
 * (an id of another shape, more than the bound, a value that is not a list of strings) is `unavailable`, never a
 * part of a set: a spec is never pinned with part of a set, and a refused answer is never taken for "none". Null,
 * undefined or empty: `none`.
 */
export function classifyChosenRecordIds(ids: unknown): ChosenRecordsOutcome {
  if (ids === null || ids === undefined) return { kind: 'none' };
  if (!Array.isArray(ids)) return { kind: 'unavailable' };
  if (ids.length === 0) return { kind: 'none' };
  const unique = new Set<string>();
  for (const id of ids) {
    if (typeof id !== 'string' || !RECORD_ID.test(id)) {
      return { kind: 'unavailable' };
    }
    unique.add(id);
  }
  if (unique.size > MAX_CHOSEN_RECORDS) return { kind: 'unavailable' };
  return { kind: 'ids', ids: [...unique].sort() };
}

/** The set a spec pins, or `undefined` for no set and for an answer that cannot be used alike (`classifyChosenRecordIds`). */
export function pinnableChosenRecordIds(
  ids: readonly unknown[] | null | undefined,
): string[] | undefined {
  const outcome = classifyChosenRecordIds(ids);
  return outcome.kind === 'ids' ? outcome.ids : undefined;
}
