import type { WorkerFeature } from '../contracts/generated/ext/pipeshub/enums';
import type { RunInputSnapshot } from './execution';

/**
 * A chat turn's `filters.people`, which every knowledge search of the run holds to. A worker that reads it
 * advertises `turn_filters`. Never guarded: an older worker would search without it (it ignores `people`), so such
 * a run waits for a worker that reads it.
 */
export const TURN_FILTERS_FEATURE: WorkerFeature = 'turn_filters';

const TURN_RECORD_FILTER_KEYS = ['people'] as const;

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

/** Whether a run's input holds its searches to people. */
export function carriesTurnFilters(
  input: RunInputSnapshot | null | undefined,
): boolean {
  if (input == null) return false;
  return Object.keys(turnRecordFiltersOf(input.filters)).length > 0;
}
