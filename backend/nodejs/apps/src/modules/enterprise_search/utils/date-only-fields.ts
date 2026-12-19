/**
 * Stored date-only fields: epoch ms at 00:00 UTC of a day. They are answered as
 * that day, `YYYY-MM-DD`, formatted in UTC, under the name with `Timestamp`
 * replaced by `Date`, so no reader's time zone moves the day.
 *
 * The names mirror `DATE_ONLY_FIELDS` in backend/python/app/models/source_dates.py;
 * a Python test compares the two lists.
 */
export const DATE_ONLY_FIELDS: ReadonlySet<string> = new Set([
  'statedDocumentTimestamp',
]);

const DAY_MS = 86_400_000;
// The days a stored date-only value may name: 1900-01-01 through 9999-12-31, 00:00 UTC (before 1970 is negative).
const DAY_MIN_MS = -2_208_988_800_000;
const DAY_MAX_MS = 253_402_214_400_000;

/** The `YYYY-MM-DD` day of a stored date-only value, read in UTC; undefined for anything else (the same rule as Python's `stated_day_ms`). */
export function isoDay(value: unknown): string | undefined {
  if (
    typeof value !== 'number' ||
    !Number.isInteger(value) ||
    value % DAY_MS !== 0 ||
    value < DAY_MIN_MS ||
    value > DAY_MAX_MS
  ) {
    return undefined;
  }
  return new Date(value).toISOString().slice(0, 10);
}

/** A `YYYY-MM-DD` day (a request body) as the epoch ms stored for it, 00:00 UTC; undefined when it is no calendar day. */
export function dateOnlyMs(day: unknown): number | undefined {
  if (typeof day !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(day))
    return undefined;
  const ms = Date.parse(`${day}T00:00:00Z`);
  return Number.isNaN(ms) || new Date(ms).toISOString().slice(0, 10) !== day
    ? undefined
    : ms;
}

export function dateOnlyApiName(field: string): string {
  return field.replace(/Timestamp$/, 'Date');
}
