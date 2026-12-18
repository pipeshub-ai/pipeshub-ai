import type { WorkerFeature } from '../contracts/generated/ext/pipeshub/enums';
import type { RunInputSnapshot } from './execution';
import {
  TURN_DATE_KEYS,
  type TurnDateKey,
} from '../../../libs/validators/turn-dates';

/**
 * A chat turn's `filters.people`, which every knowledge search of the run holds to, and its date bounds (see `turn_dates`). A worker that reads it
 * advertises `turn_filters`. Never guarded: an older worker would search without it (it ignores `people`), so such
 * a run waits for a worker that reads it.
 */
export const TURN_FILTERS_FEATURE: WorkerFeature = 'turn_filters';

/**
 * A chat turn's date bounds, which a worker carries, validates and applies to its search and to the exact record query
 * (`find_records`). A worker that does so advertises `turn_dates`. It covers those two only: the other knowledge tools
 * (listing, navigation, person, entity and value lookups) do not read the dates yet. Never guarded: a worker without it
 * lists records outside the dates through `find_records`, so such a run waits for one that reads them.
 */
export const TURN_DATES_FEATURE: WorkerFeature = 'turn_dates';

const TURN_RECORD_FILTER_KEYS = ['people'] as const;

/** The run input's date bounds: a chat turn's `createdAfter`, `createdBefore`, `modifiedAfter`, `modifiedBefore`. */
export { TURN_DATE_KEYS } from '../../../libs/validators/turn-dates';

/** The date bounds an input carries (a child run inherits them), nothing when it carries none. */
export function turnDatesOfInput(
  input: RunInputSnapshot | null | undefined,
): Partial<Record<TurnDateKey, string>> {
  const dates: Partial<Record<TurnDateKey, string>> = {};
  for (const key of TURN_DATE_KEYS) {
    const value = input?.[key];
    if (value !== undefined) dates[key] = value;
  }
  return dates;
}

/** The `people` of a turn's `filters`. */
export function turnRecordFiltersOf(
  filters: Record<string, unknown> | null | undefined,
): Record<string, unknown> {
  const kept: Record<string, unknown> = {};
  for (const key of TURN_RECORD_FILTER_KEYS) {
    const value = filters?.[key];
    if (value !== undefined && value !== null) kept[key] = value;
  }
  return kept;
}

/** Whether a run's input holds its searches to dates. */
export function carriesTurnDates(
  input: RunInputSnapshot | null | undefined,
): boolean {
  return input != null && Object.keys(turnDatesOfInput(input)).length > 0;
}

/** Whether a run's input holds its searches to people or to dates. */
export function carriesTurnFilters(
  input: RunInputSnapshot | null | undefined,
): boolean {
  if (input == null) return false;
  return (
    Object.keys(turnRecordFiltersOf(input.filters)).length > 0 ||
    Object.keys(turnDatesOfInput(input)).length > 0
  );
}
