/** The steps a capped total is rounded down to. */
const STEPS = [50, 100, 250, 500, 1_000, 2_500, 5_000, 10_000, 25_000, 50_000];

/**
 * A total the server only counted up to a cap moves between calls (155, 160, 122, 119 for the same list), so it is shown as a
 * stable floor: the largest step at most the reported count. Under the first step the count itself is shown.
 */
export function cappedFloor(count: number): number {
  const n = Math.max(0, Math.floor(count));
  let floor = n;
  if (n >= STEPS[0]) for (const step of STEPS) if (step <= n) floor = step;
  return floor;
}

/** The floor in the reader's number format, without the "+" (each caller places its own). */
export function formatCappedCount(count: number, locale?: string): string {
  return new Intl.NumberFormat(locale).format(cappedFloor(count));
}
