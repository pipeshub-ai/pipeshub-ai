/**
 * The date filter's days are the viewer's. The server compares instants only, so the bounds sent decide whose day it
 * is. Node re-reads the zone when `TZ` is set, as a browser follows the machine's.
 */
import { afterEach, describe, expect, it } from 'vitest';
import { convertDateRangeToApiFormat } from '../utils';

const original = process.env.TZ;
afterEach(() => {
  if (original === undefined) delete process.env.TZ;
  else process.env.TZ = original;
});

const ms = (iso: string) => Date.parse(iso);
/** `[from, to)` as the server is asked for it, whose upper bound is inclusive. */
const bounds = (from: string, to: string) => `gte:${ms(from)},lte:${ms(to) - 1}`;

describe.each([
  // zone, 16 December, then a day the clocks change on (where they do), each as [start, end)
  ['America/Los_Angeles', '2026-12-16T08:00Z', '2026-12-17T08:00Z', '2026-03-08', '2026-03-08T08:00Z', '2026-03-09T07:00Z'],
  ['America/Los_Angeles', '2026-12-16T08:00Z', '2026-12-17T08:00Z', '2026-11-01', '2026-11-01T07:00Z', '2026-11-02T08:00Z'],
  // The clocks go forward at midnight: the day starts at 01:00.
  ['America/Santiago', '2026-12-16T03:00Z', '2026-12-17T03:00Z', '2026-09-06', '2026-09-06T04:00Z', '2026-09-07T03:00Z'],
  ['Asia/Tokyo', '2026-12-15T15:00Z', '2026-12-16T15:00Z', '2026-03-08', '2026-03-07T15:00Z', '2026-03-08T15:00Z'],
  ['UTC', '2026-12-16T00:00Z', '2026-12-17T00:00Z', '2026-03-08', '2026-03-08T00:00Z', '2026-03-09T00:00Z'],
])('date filter in %s (%s)', (zone, start, end, changeDay, changeStart, changeEnd) => {
  const DAY = '2026-12-16';

  it('covers the picked day for On, Before, After and Between', () => {
    process.env.TZ = zone;
    expect(convertDateRangeToApiFormat(DAY, undefined, 'on')).toBe(bounds(start, end));
    expect(convertDateRangeToApiFormat(undefined, DAY, 'before')).toBe(`lte:${ms(end) - 1}`);
    expect(convertDateRangeToApiFormat(DAY, undefined, 'after')).toBe(`gte:${ms(start)}`);
    expect(convertDateRangeToApiFormat(changeDay, DAY, 'between')).toBe(bounds(changeStart, end));
    expect(convertDateRangeToApiFormat(changeDay, DAY)).toBe(bounds(changeStart, end));
  });

  it('covers the whole day when the clocks change', () => {
    process.env.TZ = zone;
    expect(convertDateRangeToApiFormat(changeDay, undefined, 'on')).toBe(bounds(changeStart, changeEnd));
  });
});
