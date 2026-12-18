import { z } from 'zod';
import { isDatetimeWithOffset } from '../utils/zod-formats';

/**
 * The four date bounds a chat turn may carry, on the source's own created / last-updated date. They are request
 * filters, held to the turn's search and `find_records`; they are never arguments the model sees. Same field names
 * and shape as `/search` and `/retrieve`; a chat turn also refuses a bad date here, because a durable run that
 * reached the AI service with one would be refused after it was admitted.
 */
export const TURN_DATE_KEYS = [
  'createdAfter',
  'createdBefore',
  'modifiedAfter',
  'modifiedBefore',
] as const;

export type TurnDateKey = (typeof TURN_DATE_KEYS)[number];

/** "YYYY-MM-DD" or an ISO 8601 datetime with an offset; the same text `/search` takes. */
export const searchDateSchema = z
  .string()
  .trim()
  .min(1, 'A date filter cannot be empty')
  .max(64, 'A date filter must be at most 64 characters')
  .optional();

export const turnDateFieldsSchema = {
  createdAfter: searchDateSchema,
  createdBefore: searchDateSchema,
  modifiedAfter: searchDateSchema,
  modifiedBefore: searchDateSchema,
};

const MINUTES_ONLY =
  /^(\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2})(Z|z|[+-]\d{2}(?::?\d{2})?)$/;
const DATE_ONLY = /^(\d{4})-(\d{2})-(\d{2})$/;
const DAY_MS = 24 * 60 * 60 * 1000;

/**
 * Epoch ms of a bound, or null when it is not a date the AI service accepts. A calendar day is the whole day in
 * UTC (an upper bound is its last millisecond); a day past the month's end is kept as the service keeps it. A
 * datetime must carry an offset.
 */
export function turnDateMs(value: string, upper: boolean): number | null {
  const day = DATE_ONLY.exec(value);
  if (day) {
    const [year, month, date] = [
      Number(day[1]),
      Number(day[2]),
      Number(day[3]),
    ];
    if (year < 1 || month < 1 || month > 12 || date < 1 || date > 31) {
      return null;
    }
    const first = utcDay(year, month - 1, 1);
    const last = new Date(utcDay(year, month, 0)).getUTCDate();
    const start =
      date <= last
        ? first + (date - 1) * DAY_MS
        : upper
          ? first + (last - 1) * DAY_MS
          : first + last * DAY_MS;
    return upper ? start + DAY_MS - 1 : start;
  }
  // `datetime.fromisoformat` (Python 3.11+) reads a time without seconds, so the turn does too.
  const full = value.replace(MINUTES_ONLY, '$1:00$2');
  if (!isDatetimeWithOffset(full)) return null;
  // The AI service has no year 0 (datetime.MINYEAR is 1); the shared format check accepts "0000".
  if (Number(value.slice(0, 4)) < 1) return null;
  const ms = Date.parse(full.replace(/([+-]\d{2})(\d{2})$/, '$1:$2'));
  return Number.isNaN(ms) ? null : ms;
}

/** Midnight UTC of a day; `Date.UTC` reads years 0 to 99 as 1900 to 1999, so the year is set apart. */
function utcDay(year: number, month: number, date: number): number {
  const d = new Date(0);
  d.setUTCFullYear(year, month, date);
  return d.getTime();
}

/** The AI service's grace for clock skew before it calls an after-bound "in the future". */
const FUTURE_GRACE_MS = 5 * 60 * 1000;

/** Refuses a bad date, an after-bound in the future, and an after-bound later than its before-bound (`createdAfter`/`createdBefore`, `modifiedAfter`/`modifiedBefore`). */
export function checkTurnDates(
  body: Partial<Record<TurnDateKey, string | undefined>>,
  ctx: z.RefinementCtx,
  now: number = Date.now(),
): void {
  const ms: Partial<Record<TurnDateKey, number>> = {};
  for (const key of TURN_DATE_KEYS) {
    const value = body[key];
    if (value === undefined) continue;
    const parsed = turnDateMs(value, key.endsWith('Before'));
    if (parsed === null) {
      ctx.addIssue({
        code: 'custom',
        path: [key],
        message: `${key} must be YYYY-MM-DD or an ISO 8601 datetime with a timezone offset`,
      });
    } else {
      ms[key] = parsed;
      // As the AI service (`time_range.py`, `_validate_not_future`): a run it would refuse is never admitted.
      if (key.endsWith('After') && parsed > now + FUTURE_GRACE_MS) {
        ctx.addIssue({
          code: 'custom',
          path: [key],
          message: `${key} cannot be in the future.`,
        });
      }
    }
  }
  for (const [after, before] of [
    ['createdAfter', 'createdBefore'],
    ['modifiedAfter', 'modifiedBefore'],
  ] as const) {
    const [from, to] = [ms[after], ms[before]];
    if (from !== undefined && to !== undefined && from > to) {
      ctx.addIssue({
        code: 'custom',
        path: [after],
        message: `${after} must be on or before ${before}`,
      });
    }
  }
}

/** The bounds a body carries, trimmed, as the run input and the stored scope hold them; nothing when it carries none. */
export function turnDatesOf(
  body: Partial<Record<TurnDateKey, unknown>> | null | undefined,
): Partial<Record<TurnDateKey, string>> {
  const out: Partial<Record<TurnDateKey, string>> = {};
  for (const key of TURN_DATE_KEYS) {
    const value = body?.[key];
    if (typeof value === 'string' && value.trim() !== '')
      out[key] = value.trim();
  }
  return out;
}
